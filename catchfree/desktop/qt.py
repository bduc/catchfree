"""Whether a desktop front end can run here, and what to say when it cannot.

Standard library only at module scope, on purpose: this file exists to be
importable on a bare server with no Qt, no display and no desktop packages at
all, so `catchfree gui` there can name what is missing instead of dying in an
import. Every PyQt6 import below is inside the function that needs it.

There are three distinct failure modes, they surface at different moments,
and they need different advice:

1. `PyQt6` is not installed -- an ImportError, at import time.
   -> `sudo apt install python3-pyqt6`
2. PyQt6 is installed but Qt cannot start -- no display, or no usable platform
   plugin. This surfaces when QApplication is constructed. Over SSH it is the
   expected case and the right advice is `catchfree web`, which needs no
   display at all.
3. Qt starts but there is no system tray -- isSystemTrayAvailable() is false.
   Not a broken installation: a bare window manager, or a Plasma session whose
   tray has been removed.

`Unavailable` is one exception carrying all three, with a `reason` a caller
can branch on and a message already written for a person. Nothing in here
raises anything else at a caller: a missing package is not a crash report.

The nastiest detail, and the reason this file is not three lines of try/except:
**a Qt platform-plugin failure does not raise.** Qt calls qFatal(), which
prints a multi-line diagnostic naming nothing a person can act on and then
aborts the process -- SIGABRT, exit 134, a core dump, no Python exception to
catch anywhere. Verified on this machine with QT_QPA_PLATFORM set to a
nonexistent plugin, and with DISPLAY/WAYLAND_DISPLAY unset. So mode 2 is
handled twice over: `display_missing()` catches the common headless case from
the environment before Qt is ever asked, and `_install_fatal_guard()` catches
whatever is left by intercepting Qt's own fatal message and exiting cleanly
from inside it. See that function for why os._exit is the right call there.
"""

import os
import sys

# What to install, and how. Named as data rather than only inside a message
# string so a future front end built on a different binding can be described
# the same way without rewriting the prose around it.
BINDING = "PyQt6"
BINDING_PACKAGE = "python3-pyqt6"

# The reasons, in the order they surface. A caller branches on these, never on
# the message text.
REASON_BINDING = "binding"
REASON_DISPLAY = "display"
REASON_TRAY = "tray"

BINDING_MESSAGE = (
    "%s is not installed, and the desktop front end needs it.\n"
    "       install it: sudo apt install %s\n"
    "       or use the browser UI, which needs nothing extra: catchfree web"
    % (BINDING, BINDING_PACKAGE))

DISPLAY_MESSAGE = (
    "Qt cannot start a GUI here: there is no display.\n"
    "       DISPLAY and WAYLAND_DISPLAY are both unset, which over SSH or on a\n"
    "       headless box is expected.\n"
    "       use the browser UI instead, which needs no display: catchfree web")

# The other half of mode 2, and a genuinely different situation: there IS a
# display (or an explicitly chosen platform), and Qt still could not bring up a
# plugin for it. Saying "there is no display" here would be a lie, which is why
# this is separate text rather than DISPLAY_MESSAGE reused -- see
# _install_fatal_guard, the only thing that prints it.
PLUGIN_MESSAGE = (
    "Qt could not start a GUI in this session: no platform plugin would load.\n"
    "       that is usually a missing Qt platform package for this session's\n"
    "       display server (wayland or xcb), or a QT_QPA_PLATFORM naming one\n"
    "       that is not installed.\n"
    "       the browser UI needs none of it: catchfree web")

# Mode 3, and it is NOT a refusal any more. It was one while the tray was the
# whole front end: a process with no window and no tray icon is invisible and,
# on a session with no tray, effectively unkillable from the desktop. The fleet
# window removed that objection -- `tray.run()` now opens the window, skips the
# icon, prints one line saying so, and Quit comes from the window itself. This
# text is therefore a WARNING, printed by `--check` beside an exit code of 0,
# and `Unavailable(REASON_TRAY)` is no longer raised anywhere.
#
# REASON_TRAY itself is kept rather than deleted. `--check` still reports the
# condition, callers still branch on the reason, and a front end that genuinely
# cannot run without a tray -- if one ever exists -- would want it back with its
# meaning intact.
TRAY_MESSAGE = (
    "Qt started, but this session has no system tray to put an icon in.\n"
    "       that is a bare window manager, or a Plasma session with the system\n"
    "       tray widget removed.\n"
    "       the fleet window opens anyway; quit it from the window itself\n"
    "       (its Quit button, or Ctrl+Q).")

# What cli.py returns for any of the three. One code, because from a shell's
# point of view they are one thing: the desktop front end did not start.
EXIT_UNAVAILABLE = 1

# Platform plugins that draw nothing and so need no display of their own. A
# QT_QPA_PLATFORM naming one of these is a deliberate choice (a test harness,
# a screenshot run) and must not be second-guessed by the environment check
# below -- offscreen in particular is how this project's own Qt tests run.
HEADLESS_PLATFORMS = ("offscreen", "minimal", "vnc", "linuxfb", "eglfs",
                      "minimalegl", "vkkhrdisplay")

# Held so the QApplication cannot be garbage collected while Qt still has
# pointers into it. A QApplication that dies under the event loop takes the
# process with it, and Python has no other reference to the one application()
# builds once its caller stops holding it.
_APP = None

# -- the optional branding icon --------------------------------------------
#
# The fleet window and its taskbar entry can wear an icon of the user's
# choosing -- in practice eCatcher's own, so the thing on the panel looks like
# the thing it replaces. Three deliberate constraints:
#
# 1. It is OPTIONAL and absent by default. Nothing ships in this repository:
#    eCatcher's icon is HMS's artwork, and this project already keeps HMS
#    material local and out of git (see CLAUDE.md on src/). A file the user
#    put in their own config directory is theirs, not something catchfree
#    redistributes.
# 2. It is the WINDOW's, never the tray's. The tray icon carries five session
#    states in shape as well as colour -- deliberately, because 22 pixels in a
#    screen corner is unreadable to anyone who cannot separate green from red
#    (see icon.py). A static image there would trade a working indicator for a
#    logo. A window title bar has no state to carry, so a static image is
#    exactly right there and costs nothing.
# 3. Absent means ABSENT -- no icon is set at all, which is what this program
#    did before there was one. It deliberately does not fall back to the
#    painted tray icon: that shape means "idle" two centimetres away on the
#    panel, and reusing it as a static brand mark would invent a state claim
#    the window is not making.
ICON_ENV = "CATCHFREE_ICON"

# Under config_dir(). A directory rather than a bare file so a later addition
# (a second size, a light/dark pair) needs no new rule about where things live.
ICON_DIR_NAME = "icons"

# Tried in order, first one that exists wins. PNG first because that is what
# comes out of eCatcher's jar; .ico because that is what comes out of the
# Windows executable; .svg last because it needs Qt's SVG plugin, which is a
# separate package on some distributions and so is the one most likely to load
# as nothing.
ICON_NAMES = ("ecatcher.png", "ecatcher.ico", "ecatcher.svg")


def branding_icon_candidates():
    """Every path branding_icon_path() will try, in order, whether or not it exists.

    Separate from the lookup so --check can show a person the whole list when
    nothing was found -- "put a file at one of these" is actionable where "no
    icon" is not.
    """
    from ..bridge import config_dir

    override = os.environ.get(ICON_ENV)
    paths = [override] if override else []
    icons = os.path.join(config_dir(), ICON_DIR_NAME)
    paths.extend(os.path.join(icons, name) for name in ICON_NAMES)
    return paths


def branding_icon_path():
    """The first candidate that is a readable file, or None.

    None is an ordinary answer, not a failure: no icon configured is the
    default state of every installation. An override in $CATCHFREE_ICON that
    does not exist falls through to the rest of the list rather than raising
    -- but --check reports it, because a path someone typed that resolves to
    nothing is worth being told about rather than silently ignoring.
    """
    for path in branding_icon_candidates():
        try:
            if os.path.isfile(path) and os.access(path, os.R_OK):
                return path
        except OSError:
            # A path long enough or odd enough to upset the OS is simply not
            # the icon; it is not a reason to fail to start a GUI.
            continue
    return None


class Unavailable(Exception):
    """The desktop front end cannot run, and this says why in words.

    `reason` is one of REASON_BINDING / REASON_DISPLAY / REASON_TRAY, for a
    caller that needs to tell them apart (--check does). str(exc) is the
    message, already wrapped and indented to sit behind cli.py's "error: "
    prefix like every other refusal in that file.
    """

    def __init__(self, reason, message):
        Exception.__init__(self, message)
        self.reason = reason


def _import_qt():
    """The one real PyQt6 import in this file, isolated so a test can break it.

    Tests must be able to exercise "PyQt6 is not installed" on a machine where
    it is, without uninstalling anything (the spec is explicit about that), and
    monkeypatching an import statement is not a thing. Patching this function
    to raise ImportError is.
    """
    from PyQt6 import QtCore, QtGui, QtWidgets
    return QtCore, QtGui, QtWidgets


def load():
    """-> (QtCore, QtGui, QtWidgets). Raises Unavailable(REASON_BINDING).

    The ImportError is deliberately not chained (`from None`): what reaches a
    person is one sentence naming the package and the command that installs
    it, never a traceback through this file.
    """
    try:
        return _import_qt()
    except ImportError:
        raise Unavailable(REASON_BINDING, BINDING_MESSAGE) from None


def binding_version():
    """"6.9.1 (Qt 6.9.2)", or None when the binding is not installed.

    For --check, which reports what IS there as well as what is not -- a
    version mismatch between the binding and the Qt it was built against is
    exactly the kind of thing a bug report should paste.
    """
    try:
        QtCore, _QtGui, _QtWidgets = load()
    except Unavailable:
        return None
    return "%s (Qt %s)" % (QtCore.PYQT_VERSION_STR, QtCore.QT_VERSION_STR)


def display_missing():
    """True when there is plainly nothing for Qt to draw on.

    Cheap, and read from the environment rather than from Qt, because the Qt
    answer to this question is an abort (see the module docstring). It catches
    the case that actually happens -- SSH into a box with no forwarding -- and
    catches it with a better message than Qt's own, before any plugin is
    loaded.

    An explicit QT_QPA_PLATFORM is trusted outright: the person naming a
    plugin knows more about this session than an environment sniff does, and
    the headless plugins (offscreen and friends) genuinely need no display.
    Whatever this misses is caught by the fatal guard instead.
    """
    platform = os.environ.get("QT_QPA_PLATFORM", "").strip()
    if platform:
        return False
    return not (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))


def _install_fatal_guard(verbose=False):
    """Turn Qt's own qFatal abort into one line and a clean exit code.

    Qt's answer to "no platform plugin could be initialized" is qFatal(): a
    four-line diagnostic listing every plugin the build has, followed by
    abort(). No exception is raised, so nothing around the QApplication
    construction can catch it; what a person gets is a core dump and a shell
    reporting signal 6.

    A message handler is called for that fatal message BEFORE the abort, and
    that is the only hook there is. So: print the advice we would have printed
    anyway, and leave through os._exit(), which returns an ordinary exit
    status instead of a signal.

    os._exit skips atexit handlers, `finally` blocks and buffered-file
    flushing, which is normally the wrong tool -- it is the right one here for
    two reasons. Qt is about to abort() regardless, which skips all the same
    things and adds a core dump. And nothing at this point in startup owns
    anything that needs releasing: application() is called before the Bridge,
    before the daemon socket is used, and long before any tunnel exists. The
    tunnel is the daemon's either way -- exiting, however abruptly, cannot
    drop it (see tray.py's Quit).

    The handler stays installed for the life of the process, so this also
    decides what Qt is allowed to say at RUN time, not only at startup:
    nothing, unless `verbose` (catchfree's own -v). Qt's chatter -- the
    warnings leading up to a fatal, plugin deprecation notices, Wayland
    protocol grumbles -- is not something a person reading "catchfree gui"
    output should have to filter, and `-v` is how a developer gets it back.
    The last few lines are kept either way, so the fatal message can quote
    what led up to it.
    """
    from PyQt6.QtCore import QtMsgType, qInstallMessageHandler

    recent = []

    def handler(mode, _context, message):
        text = (message or "").strip()
        if mode == QtMsgType.QtFatalMsg:
            detail = next((line for line in reversed(recent) if line), "")
            advice = PLUGIN_MESSAGE
            if detail:
                # One line of Qt's own words, because it names the plugin that
                # failed and nothing on this side can. The rest of Qt's
                # four-line diagnostic ("Reinstalling the application may fix
                # this problem", a list of every plugin in the build) is
                # dropped: it is advice for a different kind of program.
                advice = "%s\n       (Qt said: %s)" % (advice, detail.splitlines()[0])
            sys.stderr.write("error: %s\n" % advice)
            sys.stderr.flush()
            os._exit(EXIT_UNAVAILABLE)
        if verbose:
            sys.stderr.write("qt: %s\n" % text)
            sys.stderr.flush()
        recent.append(text)
        del recent[:-4]

    qInstallMessageHandler(handler)


def application(argv=None, verbose=False):
    """-> a QApplication. Raises Unavailable(REASON_BINDING/REASON_DISPLAY).

    Never returns None and never leaves a half-built application behind: on
    the one failure Qt refuses to raise for, the guard installed here exits
    the process instead (see _install_fatal_guard).

    Reuses an existing QApplication if one is already up -- constructing a
    second one is a hard Qt error, and the tests build one per module.

    `argv` is deliberately NOT sys.argv: Qt parses argv itself and would try
    to interpret catchfree's own flags (-v, --style-shaped ones) as its own.
    The application name is set for the benefit of the compositor and the tray
    protocol, which is the only thing Qt actually needs out of argv here.
    """
    global _APP

    _QtCore, _QtGui, QtWidgets = load()
    if display_missing():
        raise Unavailable(REASON_DISPLAY, DISPLAY_MESSAGE)
    existing = QtWidgets.QApplication.instance()
    if existing is not None:
        _APP = existing
        return existing
    _install_fatal_guard(verbose)
    app = QtWidgets.QApplication(list(argv or ["catchfree"]))
    app.setApplicationName("catchfree")
    app.setApplicationDisplayName("catchfree")
    app.setDesktopFileName("catchfree")
    # The tray is the whole front end today, and a tray application must not
    # die when its last window closes -- it has no windows at all. Explicit
    # rather than left to Qt's default (which is to quit), because the fleet
    # window landing next would otherwise make Quit happen by accident the
    # first time someone closes it.
    app.setQuitOnLastWindowClosed(False)
    # Set on the APPLICATION rather than on the fleet window, so that the
    # window, the disconnect-note dialog and the taskbar entry all wear it
    # from one line -- Qt hands an unset window its application's icon. Left
    # entirely alone when there is none, which is what this did before the
    # branding icon existed: see ICON_ENV above for why there is no fallback.
    #
    # Imported here, not at module scope: icon.py imports PyQt6 at ITS module
    # scope, and this file's whole contract is that it stays importable
    # without Qt (see the module docstring). By this line Qt is loaded.
    from .icon import window_icon

    branding = window_icon()
    if branding is not None:
        app.setWindowIcon(branding)
    _APP = app
    return app


def tray_available():
    """Whether this session has a system tray. Needs a QApplication first.

    Under QT_QPA_PLATFORM=offscreen this is genuinely False, which is how the
    no-tray path is tested on a machine that has a perfectly good tray.
    """
    from PyQt6.QtWidgets import QSystemTrayIcon
    return bool(QSystemTrayIcon.isSystemTrayAvailable())


def front_end():
    """-> the tray module, once Qt is known to be usable. Raises Unavailable.

    The only door into the PyQt6-importing half of this package. Checks the
    binding and the display FIRST, so `from . import tray` -- which imports
    PyQt6 at module scope and would otherwise raise a bare ImportError right
    past every message in this file -- can only ever run when it will succeed.
    """
    load()
    if display_missing():
        raise Unavailable(REASON_DISPLAY, DISPLAY_MESSAGE)
    from . import tray
    return tray


def check(out=None, verbose=False):
    """`catchfree gui --check`: report each of the three, open nothing, exit 0/1.

    This is what someone runs to find out why `catchfree gui` will not start,
    and what a bug report pastes -- so it reports what IS there as well as
    what is not, and it stops at the first genuine blocker rather than
    inventing answers for questions that can no longer be asked (there is no
    "is there a tray" without a QApplication).

    It constructs a QApplication, because that is the only honest way to
    answer modes 2 and 3, but it opens no window and shows no tray icon. On a
    real session that means a connection to the compositor and nothing
    visible.

    A MISSING TRAY EXITS 0. It is a warning, not a blocker: the fleet window
    opens without one, and `catchfree gui` on such a session works. Reporting
    it is still worth doing -- "where did my icon go" is a real question -- but
    exiting non-zero for it would make every script that gates on `--check`
    refuse to start a front end that runs perfectly well. See TRAY_MESSAGE.
    """
    stream = out or sys.stdout

    def line(label, value):
        stream.write("%-13s %s\n" % (label, value))

    def advice(text):
        for part in text.split("\n"):
            stream.write("%-13s %s\n" % ("", part.strip()))

    version = binding_version()
    if version is None:
        line(BINDING, "not installed")
        advice("install it: sudo apt install %s" % BINDING_PACKAGE)
        advice("or use the browser UI: catchfree web")
        return EXIT_UNAVAILABLE
    line(BINDING, version)

    try:
        app = application(verbose=verbose)
    except Unavailable as exc:
        line("display", "none")
        advice(str(exc).split("\n", 1)[-1])
        return EXIT_UNAVAILABLE
    line("display", app.platformName() or "unknown")

    _report_branding_icon(line, advice)

    if not tray_available():
        line("system tray", "not available (the window still opens)")
        advice("no icon on the panel; quit from the window itself, or Ctrl+Q")
        return 0
    line("system tray", "available")
    return 0


def _report_branding_icon(line, advice):
    """The window-icon line of --check. Never changes the exit code.

    Having no branding icon is the default and is completely fine, so this
    reports and moves on. It exists because the two ways this silently does
    nothing are both worth being told about: a path typed into $CATCHFREE_ICON
    that resolves to no file, and a file Qt cannot decode. Neither produces an
    error anywhere else -- the window simply comes up without an icon, which
    looks identical to not having configured one.
    """
    from .icon import window_icon

    path = branding_icon_path()
    override = os.environ.get(ICON_ENV)
    if path is None:
        line("window icon", "none (painted tray icon unaffected)")
        if override:
            advice("%s is set to %s, which is not a readable file"
                   % (ICON_ENV, override))
        advice("optional; to use one, put a file at:")
        for candidate in branding_icon_candidates():
            advice("  %s" % candidate)
        return
    if window_icon() is None:
        line("window icon", "%s -- Qt could not decode it" % path)
        advice("wrong format, a truncated file, or an .svg with no Qt SVG "
               "plugin installed")
        return
    line("window icon", path)

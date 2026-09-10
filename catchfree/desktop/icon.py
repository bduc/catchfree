"""The tray icon, painted rather than shipped.

Four shapes, drawn with QPainter into a QPixmap at every size a panel is
likely to ask for. No PNGs in the repository: the shapes are a circle and a
bar, a directory of binary assets is a maintenance burden nobody edits
correctly, and a painted icon renders crisply at whatever size a HiDPI Plasma
panel actually asks for instead of at the three someone happened to export.

THE PALETTE IS THE WEB UI'S, not a second one invented here. style.css's rule
-- "colour carries state and nothing else" -- carries over unchanged, and so
do the two sets of values: the dark-theme greens/ambers/reds when the desktop
is dark, the light-theme ones when it is light, exactly as the CSS switches
them under `@media (prefers-color-scheme: light)`. That is what keeps the tray
legible on both a light and a dark Plasma panel: neither set clears 3:1
against both panel colours on its own (measured: #4cc38a is 6.9:1 on Plasma's
dark panel and 1.9:1 on its light one), so the icon follows the session's own
colour scheme rather than trying to find one colour that survives both.

SHAPE CARRIES STATE TOO, not just colour. A tray icon is 22 pixels in the
corner of a screen, far from any label, and a person who cannot separate green
from red gets nothing at all from a palette:

    connected   a filled disc, green   -- settled, live
    degraded    a filled disc, amber   -- live, but one subnet went to host
                                          routes; the shape says "there is a
                                          tunnel", the colour says "not the
                                          way you asked for"
    connecting  a thick hollow ring    -- in progress; the web UI's own
                                          "active step" dot, which is hollow
    idle        a thin hollow ring     -- the web UI's idle dot, grey
    failed      a filled disc with a transparent bar punched through it

DEGRADED SHARES CONNECTING'S AMBER AND CONNECTED'S SHAPE, deliberately. Those
are the two facts about it, and each is carried by the channel that already
means it here: colour is state, shape is progress. A fifth colour would be a
fifth thing to distinguish at 22 pixels for no gain, and a fifth shape would
imply it is a different KIND of thing from a connection, which it is not -- it
is a connection with a caveat. The web UI reaches the same place from the other
direction: `body[data-card="conflict"] { --state: var(--warn) }` is the same
amber as connecting, on a card that is otherwise the connected one.

The bar is punched with CompositionMode_Clear rather than painted in a
background colour, because the background is a panel this process cannot see:
a transparent cut reads on any panel, a "white" bar reads on exactly one.
"""

from PyQt6.QtCore import QRectF, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap

from .menu import CONNECTED, CONNECTING, DEGRADED, FAILED, IDLE

# style.css :root -- the dark theme's state colours, plus --text-dim for idle
# (idle is not a state worth a colour; the web UI's idle dot is grey too).
# DEGRADED reads --warn, the same variable style.css gives a conflicted card.
DARK = {
    CONNECTED: "#4cc38a",
    CONNECTING: "#e0a13a",
    DEGRADED: "#e0a13a",
    FAILED: "#e5615a",
    IDLE: "#8b959d",
}

# style.css's `@media (prefers-color-scheme: light)` block, same five names.
LIGHT = {
    CONNECTED: "#1a7f52",
    CONNECTING: "#8a5a05",
    DEGRADED: "#8a5a05",
    FAILED: "#c33a33",
    IDLE: "#5b666e",
}

# style.css's --border, the hairline it separates every surface with. Not a
# state, so it is deliberately not in the two dicts above: nothing may look it
# up by passing a tray state and getting chrome back.
DARK_BORDER = "#2f373e"
LIGHT_BORDER = "#d5dade"

# The sizes a QIcon carries. A tray asks for whatever its panel is, times the
# device pixel ratio, and picks the nearest pixmap at or above it; giving it
# 64 means a 200% HiDPI panel at 32 logical pixels still gets a painted shape
# rather than an upscaled one.
SIZES = (16, 22, 24, 32, 48, 64)


def is_dark(app):
    """Whether this desktop is running a dark colour scheme.

    Qt 6.5+ answers this directly through QStyleHints.colorScheme(), which on
    Plasma reflects the session's own scheme -- and therefore the panel's,
    since the panel follows it by default. That answer is Unknown under some
    platform plugins (the offscreen one used by this project's tests, for
    instance), so the fallback reads the application palette's window colour
    and asks whether it is closer to black than to white. Both are cheap and
    neither needs a window.
    """
    from PyQt6.QtGui import QGuiApplication

    hints = QGuiApplication.styleHints()
    scheme = getattr(hints, "colorScheme", None)
    if scheme is not None:
        value = scheme()
        if value == Qt.ColorScheme.Dark:
            return True
        if value == Qt.ColorScheme.Light:
            return False
    window = app.palette().window().color()
    return window.lightness() < 128


def state_color(state, dark):
    """The QColor for one tray state, from the palette this session calls for.

    An unknown state renders as idle rather than raising: a colour lookup is
    not where a front end should fall over, and grey is the honest answer to
    "we do not know what is going on".
    """
    palette = DARK if dark else LIGHT
    return QColor(palette.get(state, palette[IDLE]))


def dim_color(dark):
    """style.css's --text-dim: the greyscale for chrome, and for DATA.

    The traffic graph in the connection card draws in this and in nothing else.
    Colour carries state in this project and a throughput reading is not a
    state -- a busy download is not "good" -- so it gets the same grey as a
    label or a unit, which is the decision `.spark-canvas` already records on
    the web UI's side.

    The same value as the IDLE tray state's, because IDLE *is* --text-dim
    there too (see DARK/LIGHT above): one token read from one place, rather
    than a second grey defined next to the first and free to drift from it.
    """
    palette = DARK if dark else LIGHT
    return QColor(palette[IDLE])


def border_color(dark):
    """style.css's --border, for a hairline that separates rather than states."""
    return QColor(DARK_BORDER if dark else LIGHT_BORDER)


def paint(state, size, dark):
    """-> a QPixmap of one state at one size. See the module docstring for the
    four shapes and why they differ by more than colour."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        colour = state_color(state, dark)
        # An eighth of the icon on every side: enough that a panel's own
        # padding does not clip the stroke, small enough that the shape still
        # fills the space it was given.
        inset = size / 8.0
        box = QRectF(inset, inset, size - 2 * inset, size - 2 * inset)
        if state in (CONNECTING, IDLE):
            width = size * (0.18 if state == CONNECTING else 0.11)
            pen = QPen(colour)
            pen.setWidthF(width)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            # Inset by half the stroke: QPainter centres a pen on the path, so
            # drawing the full box would put half the stroke outside it.
            painter.drawEllipse(box.adjusted(width / 2, width / 2,
                                             -width / 2, -width / 2))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(colour)
            painter.drawEllipse(box)
            if state == FAILED:
                # Punched, not painted: see the module docstring.
                painter.setCompositionMode(
                    QPainter.CompositionMode.CompositionMode_Clear)
                height = max(1.0, size * 0.16)
                painter.drawRect(QRectF(0, (size - height) / 2.0, size, height))
    finally:
        # Explicit, and in a finally: a QPainter still active when its
        # QPixmap is garbage collected is a Qt warning at best and a crash at
        # worst, and `paint` is called from a signal handler often enough that
        # an exception on the way through must not leave one open.
        painter.end()
    return pixmap


def icon(state, dark):
    """-> a QIcon carrying every size in SIZES, for the panel to choose from."""
    result = QIcon()
    for size in SIZES:
        result.addPixmap(paint(state, size, dark))
    return result


def window_icon():
    """The user's own branding icon for the WINDOW, or None if they have none.

    This is the one image in the front end that is not painted, and it is
    deliberately not the tray's -- see qt.py's branding-icon comment for all
    three reasons, the load-bearing one being that the tray icon carries state
    in its shape and a logo cannot.

    None when no file is configured, and also when a file IS configured but Qt
    could not decode it. That second case has to be checked explicitly:
    QIcon(path) does not raise or return None for a corrupt file, an empty
    file, or an SVG on a system with no SVG plugin -- it hands back a
    perfectly ordinary QIcon that happens to draw nothing. Setting that on a
    window is worse than setting nothing, because the window then has an icon
    the desktop renders as blank space and there is no error anywhere saying
    why.
    """
    from . import qt

    path = qt.branding_icon_path()
    if not path:
        return None
    candidate = QIcon(path)
    if candidate.isNull() or not candidate.availableSizes():
        return None
    return candidate


# The fleet table's status dot, per DEVICE status -- a different vocabulary
# from the five SESSION states above, and deliberately so: those describe what
# this client is doing, these describe what Talk2M last said about a machine at
# a customer site.
#
# The shapes are style.css's, so the two front ends read the same:
#   online    filled, --ok      the common good case
#   offline   NOTHING           the common other case; see below
#   waking    filled, --warn    coming up
#   approval  hollow, --warn    waiting on someone
#   disabled  filled, grey      switched off in Talk2M; waiting will not help
#   unknown   dashed, grey      Talk2M did not say
#
# Offline draws nothing at all. A fleet is mostly online or offline, and across
# 280 rows a green disc against blank space is read at a glance where green
# against grey rings is a thing to compare. It also means anything at all in
# that column is worth a second look, which is the useful signal once the two
# common cases are green and blank.
DEVICE_DOT = {
    "online": (CONNECTED, "fill"),
    "waking": (CONNECTING, "fill"),
    "approval": (CONNECTING, "hollow"),
    "disabled": (IDLE, "fill"),
    "unknown": (IDLE, "dashed"),
    # "offline" is deliberately absent: no entry means no dot.
}


def device_dot(status, size, dark):
    """-> a QPixmap for one device status, or None when nothing should be drawn.

    None rather than a transparent pixmap: a caller handing None to Qt's
    DecorationRole gets no decoration and no space reserved for one, which is
    what "offline draws nothing" has to mean in a table.
    """
    shape = DEVICE_DOT.get(status)
    if shape is None:
        return None
    state, style = shape
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        colour = state_color(state, dark)
        # Smaller than the tray's shapes: this sits beside text in a table row
        # rather than alone on a panel, and a disc the height of the line would
        # shout where the web UI's 8px dot murmurs.
        inset = size * 0.28
        box = QRectF(inset, inset, size - 2 * inset, size - 2 * inset)
        if style == "fill":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(colour)
            painter.drawEllipse(box)
        else:
            width = max(1.0, size * 0.10)
            pen = QPen(colour)
            pen.setWidthF(width)
            if style == "dashed":
                pen.setStyle(Qt.PenStyle.DotLine)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(box.adjusted(width / 2, width / 2,
                                             -width / 2, -width / 2))
    finally:
        painter.end()
    return pixmap


def device_icon(status, dark):
    """-> a QIcon for one device status, or None when nothing should be drawn."""
    sizes = [size for size in SIZES if size <= 32]
    first = device_dot(status, sizes[0], dark)
    if first is None:
        return None
    result = QIcon()
    result.addPixmap(first)
    for size in sizes[1:]:
        result.addPixmap(device_dot(status, size, dark))
    return result

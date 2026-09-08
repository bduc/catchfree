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

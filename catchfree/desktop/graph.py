"""What the traffic graph shows, decided without Qt.

Standard library only, and no PyQt6 anywhere in it -- the same rule `menu.py`,
`fleet.py` and `logs.py` follow, for the same reason. How much history is held,
when a reading ages out, what a missing reading means, where the top of the
axis comes from, what the peak reads as and where every point of the line
lands: all of those are decisions, and decisions in this project belong
somewhere they can be tested without a toolkit, a display or an account.
`window.py`'s `_Spark` turns what this module returns into `drawPolyline` calls
and decides nothing at all.

THE ONE RULE THIS MODULE EXISTS TO HOLD: A NULL IS A GAP, NEVER A ZERO.
`rxRate`/`txRate` are a difference between two counter reads, so the FIRST
sample after a connect legitimately has totals and no rate -- stats.py's
Sampler drops the rate rather than inventing one whenever its baseline is
missing, belongs to another interface, or went backwards. Plotting that as
0 B/s would draw a line claiming the tunnel carried nothing, when the truth is
that nobody had measured it yet. So a null breaks the line, in every case, and
`plot()` hands back ONE POLYLINE PER UNBROKEN RUN precisely so the widget
cannot join two runs across a gap by accident. app.js settled the same rule for
the same two sparklines (its `pushHistory` comment says so); this is that rule
in Python, not a port of the code around it.

`rtt` and `loss` are NOT like that. They come from a ping and need no baseline,
so they are not null on the first sample and nothing here pretends otherwise --
they are simply not plotted, because this graph is throughput. The statistics
rows beside it (fleet.statistics_rows) are where they are read.

A SECOND KIND OF GAP, which the browser has no equivalent for: TIME. This
buffer is fed by the fleet window's own 1 Hz poll, and that poll stops while
the window is hidden (see window.push_stats) and slows to a crawl while the
daemon is inside a connect. Two readings a minute apart are not a minute-long
trend, so anything further apart than MAX_GAP_SECONDS breaks the line as
surely as a null does. The x axis is TIME here, not sample index, which is
what makes that possible and what keeps the trace honest after a pause.

COLOUR IS NOT A DECISION THIS MODULE MAKES, because there is none left to
make. Colour carries state and nothing else in this project, and a rate is
DATA -- so the line is drawn in the greyscale the rest of the chrome uses,
which is what `icon.dim_color` is. A download is not drawn in green for being
"good", the same decision style.css already made for `.spark-canvas`.
"""

import math
import time

from ..display import DASH, format_rate

# The two directions, and the key each one reads out of a Bridge.stats() dict.
# Named rather than passed as raw key strings so a caller cannot ask for the
# "rxBytes" series and get a graph of a counter that only ever goes up.
RX = "rx"
TX = "tx"
DIRECTIONS = (RX, TX)
RATE_KEYS = {RX: "rxRate", TX: "txRate"}

# The eyebrow over each graph, and the word a screen reader gets. "in"/"out"
# rather than "down"/"up" for the same reason menu.throughput_text gives: the
# card already says "up 0:04:12" a centimetre away, and one word doing two
# jobs that close together is a word nobody reads twice.
ARROWS = {RX: "↓", TX: "↑"}
DIRECTION_WORDS = {RX: "in", TX: "out"}

# How much history is on screen, and how often it is fed. Sixty seconds is
# app.js's STATS_HISTORY, and the reason is the same: long enough that a burst
# has shape, short enough that "right now" is still what the graph is about.
WINDOW_SECONDS = 60.0
SAMPLE_INTERVAL = 1.0

# How far apart two readings may be and still be joined by a line. Two and a
# half polls: a poll that slipped a little is still a trend, a window that was
# hidden for a minute is not. See the module docstring's second kind of gap.
MAX_GAP_SECONDS = 2.5 * SAMPLE_INTERVAL

# The margin left around the trace, in the widget's own logical pixels. Small:
# it exists so a line at the peak or at zero is not clipped in half by the edge
# of the widget, not to make a frame. app.js's `pad` is the same 2.
PADDING = 2.0

# A hard ceiling on the buffer, and NOT a second ageing rule -- age is the only
# rule that decides what is on screen. Ten times what a 1 Hz poll can produce
# in WINDOW_SECONDS, so it can only ever fire for a caller already doing
# something pathological, and it bounds the memory of a process that is
# expected to run for weeks.
MAX_SAMPLES = 10 * (int(WINDOW_SECONDS / SAMPLE_INTERVAL) + 1)


def expected_samples(window=WINDOW_SECONDS, interval=SAMPLE_INTERVAL):
    """How many readings a full buffer holds at the ordinary poll rate.

    Sixty-one, not sixty: a minute of history at 1 Hz has a reading at each
    end of it. Nothing depends on the number -- `record` ages by time, never
    by count -- but a test that pins the buffer's size needs it stated once
    rather than recomputed in the assertion it is checking.
    """
    return int(float(window) / float(interval)) + 1


def rate_of(stats, direction):
    """One direction's rate out of a Bridge.stats() dict. None if not measured.

    None is the ONLY answer for a missing key, an explicit null, a bool, a
    string, a NaN or an infinity -- never 0.0, which is a measurement claiming
    the tunnel was idle. A negative can only mean a counter went backwards
    under the sampler; stats.py already refuses to report one (its `delta >= 0`
    guard), and this refuses to plot one if a future backend ever does.
    """
    value = (stats or {}).get(RATE_KEYS.get(direction))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if math.isnan(value) or math.isinf(value) or value < 0.0:
        return None
    return value


def peak(series):
    """The largest reading in a series, or None when there is not one.

    None rather than 0.0 for an empty or entirely unmeasured series: those are
    "nothing has been read yet", and a peak of zero is the different, real
    claim that a full minute of measurement found no traffic at all.
    """
    best = None
    for _when, value in series or ():
        if value is not None and (best is None or value > best):
            best = value
    return best


def peak_text(value):
    """The label beside the graph: "peak 12.0 KiB/s", or a dash.

    Through display.format_rate, so this number and `catchfree status --stats`
    and the web UI's own spark-peak can never disagree about what 12288 B/s
    is called. Labelled with the word, unlike app.js's, because in a native
    card there is no stylesheet to tell this number apart from the live rate
    two rows above it -- and a peak mistaken for the current rate is worse
    than a slightly longer label.
    """
    return DASH if value is None else "peak %s" % format_rate(value)


def label(direction, window=WINDOW_SECONDS):
    """The eyebrow over one graph: "↓ 60s"."""
    return "%s %ds" % (ARROWS.get(direction, ""), int(window))


def accessible_text(direction, value, window=WINDOW_SECONDS):
    """What a screen reader is told about one graph.

    A painted line says nothing to anyone who cannot see it, and this window's
    rule is that a picture is never the only carrier -- the same reason every
    checklist row carries STEP_WORDS. The peak is the one number that makes
    the shape mean anything, so it is the one that goes here.
    """
    word = DIRECTION_WORDS.get(direction, direction)
    return "Traffic %s over the last %d seconds, %s" % (
        word, int(window), peak_text(value))


def plot(series, now=None, window=WINDOW_SECONDS, max_gap=MAX_GAP_SECONDS):
    """-> (segments, peak) for one direction. The whole of the drawing decided.

    `segments` is a list of polylines in UNIT coordinates: x runs from 0 at
    `now - window` to 1 at `now`, y from 0 at no traffic to 1 at the peak.
    Unitless deliberately -- the widget owns pixels, and a decision layer that
    knew about them could not be checked without one. `to_pixels` is the whole
    of the conversion, and it is here rather than there for the same reason.

    THE AXIS AUTO-SCALES, and the peak it scales to is the peak of what is
    ACTUALLY ON SCREEN -- computed after the window has been applied, never
    over the whole buffer -- so the number the label prints is the number the
    top of the line is at. A flat 2 KiB/s and a flat 2 MiB/s therefore draw
    identically and are told apart by that label, which is the honest way
    round: the shape is the trend, the label is the magnitude.

    A series whose every reading is zero scales against 1 rather than 0 (no
    division by zero, and every point lands on the baseline) and still reports
    a peak of 0.0 -- which is a real measurement and reads as "0 B/s", not as
    a dash.

    `now` defaults to the newest sample's own timestamp, which pins the trace
    to the right-hand edge. The widget passes the real clock instead, so a
    buffer nobody has fed for twenty seconds shows twenty seconds of empty
    space rather than pretending its last reading is current.
    """
    series = list(series or ())
    if now is None:
        now = series[-1][0] if series else 0.0
    window = float(window)
    if window <= 0:
        window = 1.0
    # The visible slice first, so everything below -- the peak, the scale and
    # the gap rule -- is about what is drawn and nothing else.
    kept = [(when, value) for when, value in series if now - when <= window]
    top = peak(kept)
    if top is None:
        return [], None                # nothing measured yet: a blank graph
    scale = top if top > 0 else 1.0

    segments = []
    current = []
    previous = None
    for when, value in kept:
        if previous is not None and (when - previous) > max_gap:
            if current:
                segments.append(current)
                current = []
        previous = when
        if value is None:
            if current:
                segments.append(current)
                current = []
            continue
        age = now - when
        if age < 0.0:
            age = 0.0                  # a reading taken since `now` was read
        current.append((1.0 - age / window, value / scale))
    if current:
        segments.append(current)
    return segments, top


def to_pixels(segments, width, height, pad=PADDING):
    """Unit coordinates -> the widget's own, in logical pixels.

    y is flipped here, because a widget's origin is the top left corner and a
    graph's is the bottom left one, and the padding is applied on all four
    sides so a line at the peak or at zero is not sliced in half by the edge.

    A widget too small to hold twice the padding still gets a line rather than
    an inside-out one: the usable span never falls below a pixel. That is not
    hypothetical -- this thing lives in a card the person can drag to any
    height they like.
    """
    span_x = max(1.0, float(width) - 2.0 * pad)
    span_y = max(1.0, float(height) - 2.0 * pad)
    bottom = max(float(pad), float(height) - pad)
    return [[(pad + x * span_x, bottom - y * span_y) for x, y in segment]
            for segment in segments]


def device_aligned(value, ratio=1.0):
    """A hairline's coordinate, snapped to the middle of a device pixel row.

    A one-pixel line drawn at an integer coordinate straddles two rows of
    device pixels and comes out as two half-lit ones -- grey mush at 1x, and
    mush in a different place at 2x. Snapping to n + 0.5 in DEVICE pixels and
    converting back is what makes the baseline a line on a HiDPI screen.

    This is the only part of devicePixelRatio that is still ours: Qt sizes and
    scales a widget's backing store for it already, which is exactly the work
    app.js has to do by hand because a <canvas> has no such thing.
    """
    try:
        ratio = float(ratio)
    except (TypeError, ValueError):
        ratio = 1.0
    if ratio <= 0 or math.isnan(ratio) or math.isinf(ratio):
        ratio = 1.0
    return (math.floor(value * ratio) + 0.5) / ratio


class TrafficHistory(object):
    """The last minute of rx and tx rates, oldest first.

    One buffer for both directions, holding (when, rx, tx) triples rather than
    two buffers of (when, value): the two rates always arrive from the same
    `stats()` reading, and splitting them would be two things to keep in step
    for no gain -- including two chances to trim one and not the other.

    AGED BY TIME, NEVER BY COUNT. A ring of the last N readings assumes they
    arrive at a fixed rate, and these do not: the poll drops to 5 s while the
    window is hidden, and stops altogether while the daemon is inside a
    connect. Sixty entries would then be "the last five minutes" drawn as if
    it were the last minute. Ageing by the clock is the only rule that stays
    true, and MAX_SAMPLES is a memory bound rather than a second one.

    THE BUFFER IS EMPTIED WHEN THE TUNNEL GOES DOWN -- by the window, which is
    what knows (see FleetWindow.render). A new connection to another customer's
    site must not open onto the shape of the last one's traffic.

    `clock` is monotonic rather than wall time: this measures elapsed seconds
    between two readings, and a machine that resumed from suspend or stepped
    its clock must not produce a sample an hour in the past or a line drawn
    across the whole graph.
    """

    def __init__(self, window=WINDOW_SECONDS, clock=time.monotonic):
        self._window = float(window)
        self._clock = clock
        self._samples = []              # [(when, rx or None, tx or None)]

    def __len__(self):
        return len(self._samples)

    def clear(self):
        """Forget everything. -> True when there was something to forget.

        The return value is what lets the caller skip a repaint for the case
        that happens every second an idle window is open: clearing a buffer
        that is already empty.
        """
        if not self._samples:
            return False
        self._samples = []
        return True

    def record(self, stats, now=None):
        """One poll's reading, both directions. -> the number of samples held.

        A rate that is not measured is stored AS None and not dropped: the
        moment it happened is part of the shape, and a dropped null would let
        the line close over a gap it should break at.

        A reading stamped EARLIER than the one before it empties the buffer
        rather than joining it. time.monotonic cannot do that, but an injected
        clock can, and the alternative is worse than losing a minute of
        history: a sample that sits permanently "in the future" is never aged
        out and is drawn pinned to the right-hand edge for ever after.
        """
        when = self._clock() if now is None else float(now)
        if self._samples and when < self._samples[-1][0]:
            self._samples = []
        self._samples.append((when, rate_of(stats, RX), rate_of(stats, TX)))
        self._trim(when)
        return len(self._samples)

    def series(self, direction):
        """One direction as [(when, value)], oldest first. Nulls included."""
        index = 1 if direction == RX else 2
        return [(sample[0], sample[index]) for sample in self._samples]

    def plot(self, direction, now=None):
        """-> plot() of one direction, against this buffer's own clock.

        Trims first, so a graph repainted after a pause ages out what it should
        rather than redrawing a minute that has already gone by.
        """
        when = self._clock() if now is None else float(now)
        self._trim(when)
        return plot(self.series(direction), now=when, window=self._window)

    def _trim(self, now):
        samples = self._samples
        cut = 0
        while cut < len(samples) and now - samples[cut][0] > self._window:
            cut += 1
        if cut:
            del samples[:cut]
        del samples[:-MAX_SAMPLES]

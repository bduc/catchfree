"""What the two log panes show, decided without Qt.

Standard library only, and no PyQt6 anywhere in it -- the same rule `menu.py`
and `fleet.py` follow, for the same reason. `logpane.py` turns what is here
into widgets and decides nothing.

THE TWO PANES ARE TWO DIFFERENT THINGS, and the whole reason this module
names them separately rather than calling both "the log":

  * THE DEVICE LOG is the history of one customer site. It is Talk2M's own
    permanent logbook for a device (`Device.getLogLines`, see backend.py's
    logbook note), and Talk2M writes to it as well as people do -- a status
    change, a colleague connecting, a note somebody left after a repair. It
    answers "who was on this machine, when, and what did they do", it is
    about the SELECTED row, and it survives every restart of everything.
  * THE SESSION LOG is what this client is doing right now. It is
    `session.Event`s -- the five connect steps, plus every line openvpn wrote
    on its own stdout -- and it is gone when the daemon's buffer rolls over.
    It answers "why is this connect taking fifteen seconds".

NOTHING HERE IS NEW. Every rule below was settled in `web/assets/app.js`
first -- deviceLogLine(), loadDeviceLog(), deviceLogPanel(), sourceOf() and
renderLogs() -- and is written here in Python so the two front ends cannot
drift apart. Where the wording differs it is because the surface differs, and
the docstring says so. In particular:

  * Newest first. Talk2M hands a block back oldest-first, which reads well as
    a story and badly in a pane that opens at its own top.
  * A line that does not match the expected grammar is NEVER dropped. Only
    the leading timestamp is ever pulled off; everything else is one field,
    unparsed, because a grammar built on an unconfirmed format would silently
    mangle the one thing worth reading.
  * Three outcomes, and they are three: entries, no entries, and a refusal.
    These calls are role-gated and genuinely fault for a non-admin user, so
    "no entries" and "you may not read this" must never look alike.
  * Two sources, not three. session.Event carries no source field: `step` is
    either "log" (openvpn's own stdout, forwarded verbatim) or one of the
    connect steps. A Talk2M API call is not an event at all -- it happens
    INSIDE a step -- so an "API" chip would filter a list that can never
    match it.
"""

import re

# -- one line of Talk2M's own logbook --------------------------------------

# The grammar, per eCatcher's parser (PROTOCOL.md's "The per-device logbook",
# read off decompiled code rather than off the wire, and matched against real
# entries from the user's own account): an ISO-8601 timestamp, a space, then
# everything else -- category, entity, message -- left exactly as sent. The
# same expression as app.js's LOG_LINE_TIMESTAMP, DOTALL for the same reason:
# a person's own note can contain a newline (real accounts have them), and it
# has to stay inside the captured message rather than stopping the match.
LOG_LINE_TIMESTAMP = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?) (.*)$",
    re.DOTALL)


def split_log_line(raw):
    """One raw line -> (timestamp, rest). ("", the whole line) when it does not match.

    The caller draws the timestamp dim and the rest normally; a line that does
    not match is drawn whole, in one piece, and never discarded. That is the
    entire parsing this project does to a log line, deliberately -- see the
    module header, and backend.log_block(), which refuses to parse further for
    the same reason.

    Anything that is not a string at all is str()-ed rather than dropped: a
    daemon that one day sends a number where a line was expected should show
    up on screen as that number, not as a missing entry.
    """
    text = raw if isinstance(raw, str) else str(raw)
    match = LOG_LINE_TIMESTAMP.match(text)
    if match is None:
        return "", text
    return match.group(1), match.group(2)


# -- the device log's three outcomes ---------------------------------------

DEVICE_LOG_OK = "ok"
DEVICE_LOG_EMPTY = "empty"
DEVICE_LOG_REFUSED = "refused"
# Not an outcome: what is on screen between asking and being answered.
DEVICE_LOG_LOADING = "loading"
# Not an outcome either: no row is selected, so there is no history to want.
DEVICE_LOG_NONE = "none"

DEVICE_LOG_LOADING_TEXT = "Loading…"
DEVICE_LOG_NONE_TEXT = "Select a device to see its history."
DEVICE_LOG_EMPTY_TEXT = "No entries yet."
# The two refusal fallbacks, kept apart because they send someone to two
# different places: Talk2M said no (role-gated, see backend.py) versus the
# catchfree daemon could not be reached at all.
DEVICE_LOG_REFUSED_TEXT = "Could not read this device's log."
DEVICE_LOG_UNREACHABLE_TEXT = "Could not reach the catchfree service."
# Said when Talk2M reports there is more behind what it sent. The number is
# backend.DEVICE_LOG_LINES' business, not this module's, so it is not quoted.
DEVICE_LOG_MORE_TEXT = "Older entries exist; showing the most recent ones."


def fault_text(error, fallback):
    """A Bridge error envelope -> one line for a person. Never empty.

    `%s -- %s` rather than window.py's two-line `%s\\n%s` because this lands in
    a one-line status label inside a pane, not in a card that can grow. Same
    two fields either way, and the hint is never dropped: it is the half that
    says what to do about it.
    """
    error = error if isinstance(error, dict) else {}
    message = error.get("message") or fallback
    hint = error.get("hint")
    return "%s -- %s" % (message, hint) if hint else message


def device_log_state(result):
    """A Bridge.device_log() answer -> (outcome, lines, note).

    `lines` are newest first, already; `note` is the one line the pane shows
    beside (or instead of) them. The four things this has to tell apart:

      ok        entries, and possibly a note saying there are older ones
      empty     the call worked and this device has no logbook entries
      refused   Talk2M said no, or the daemon could not be reached
      refused   ...including a block Talk2M answered with a non-zero `code`.
                eCatcher itself only trusts `lines` when code == 0 (see
                backend.log_block), so a partial answer is reported as a
                refusal rather than rendered as if it were the whole log.

    `result` may be an Exception rather than a dict: Worker.done carries
    whatever the submitted call raised (see tray.py's Worker). That is the
    "could not reach the service" branch, and it must not raise here -- this
    runs on the GUI thread, on the path that draws a pane.
    """
    if isinstance(result, dict) and result.get("ok"):
        block = result.get("result")
        block = block if isinstance(block, dict) else {}
        code = block.get("code")
        if code:
            return (DEVICE_LOG_REFUSED, [],
                    block.get("message") or DEVICE_LOG_REFUSED_TEXT)
        raw = block.get("lines")
        lines = [line for line in raw if isinstance(line, str)] \
            if isinstance(raw, (list, tuple)) else []
        if not lines:
            return DEVICE_LOG_EMPTY, [], DEVICE_LOG_EMPTY_TEXT
        # Reversed rather than sorted: the block's own order is Talk2M's, and
        # the timestamps are text this module has already decided not to parse.
        lines.reverse()
        return (DEVICE_LOG_OK, lines,
                DEVICE_LOG_MORE_TEXT if block.get("moreData") else "")
    if isinstance(result, dict):
        return (DEVICE_LOG_REFUSED, [],
                fault_text(result.get("error"), DEVICE_LOG_REFUSED_TEXT))
    return DEVICE_LOG_REFUSED, [], DEVICE_LOG_UNREACHABLE_TEXT


# -- the session log -------------------------------------------------------

SOURCE_ALL = "all"
SOURCE_SESSION = "session"
SOURCE_OPENVPN = "openvpn"

# The three filter buttons, in the order they appear. Exactly app.js's
# .log-filters, and exactly as many: see the module header for why there is no
# fourth one.
SOURCES = ((SOURCE_ALL, "All"),
           (SOURCE_SESSION, "Session"),
           (SOURCE_OPENVPN, "OpenVPN"))

SESSION_LOG_EMPTY_TEXT = "Nothing yet."
SESSION_LOG_FILTERED_TEXT = "Nothing from this source yet."


def source_of(step):
    """Which of the two sources an event came from. app.js's sourceOf()."""
    return SOURCE_OPENVPN if step == "log" else SOURCE_SESSION


def session_log_line(event):
    """One event as one line: `step  message  (detail)`.

    The step is dropped for an openvpn line, which has none worth showing --
    "log" is a bucket, not a stage. Identical to app.js's logLine(), including
    the double spaces, which are what separate the three parts without
    inventing a punctuation scheme for a pane that is already monospaced.
    """
    event = event if isinstance(event, dict) else {}
    step = event.get("step")
    head = "" if step == "log" else "%s  " % step
    detail = event.get("detail")
    tail = "  (%s)" % detail if detail else ""
    return "%s%s%s" % (head, event.get("message") or "", tail)


def session_log_lines(events, source=SOURCE_ALL, limit=None):
    """The buffered events as lines, newest first, filtered by source.

    NEWEST FIRST, which is where this pane deliberately parts company with
    app.js. The browser's log is a tall <pre> that follows its own tail and
    goes out of its way not to yank a reader back down mid-connect; this is a
    short pane at the bottom of a window whose job is the fleet table, and it
    is rebuilt from scratch whenever an event arrives -- ten times a second
    while openvpn is talking. Newest first means the line that just arrived is
    the one already on screen, with no scroll-following heuristic to get wrong
    and nothing to yank.

    `limit` caps what is BUILT, not what is kept: the buffer behind this is
    bounded by window.py's EVENT_MEMORY, and a filter that matches everything
    would otherwise format all of it on every event.
    """
    lines = []
    for event in reversed(list(events or ())):
        event = event if isinstance(event, dict) else {}
        if source != SOURCE_ALL and source_of(event.get("step")) != source:
            continue
        lines.append(session_log_line(event))
        if limit is not None and len(lines) >= limit:
            break
    return lines


def session_log_note(events, source=SOURCE_ALL):
    """What to say when the pane has no lines to show. "" when it has some.

    Two sentences, not one, because they mean different things: nothing has
    happened at all, or nothing has happened FROM THIS SOURCE -- and the
    second one is a filter someone can undo.
    """
    if session_log_lines(events, source, limit=1):
        return ""
    if source != SOURCE_ALL and session_log_lines(events, SOURCE_ALL, limit=1):
        return SESSION_LOG_FILTERED_TEXT
    return SESSION_LOG_EMPTY_TEXT

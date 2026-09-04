"""The wire format, and the scrub that runs before anything leaves the process.

Newline-delimited JSON, one frame per line. Kept apart from daemon.py so the
framing can be tested without a socket, and so exactly one module decides what a
frame looks like.
"""

import json
import re

from .dump import json_default

# The cap exists because an unprivileged client is on the other end of this socket
# and must not be able to make the root daemon buffer without limit. 16 MiB is the
# size, not an arbitrary round number: `dump` is the one call that gets close to
# it -- a fleet of a few hundred devices, with everything the API exposes for
# each, serialises to roughly 2 MB -- so this leaves headroom for that to grow
# well past what any real account has without moving the cap again.
MAX_LINE = 16 << 20


class FrameError(Exception):
    """A line that is not a frame we can act on."""


def encode(obj):
    """One frame, newline-terminated.

    json.dumps escapes newlines inside strings, so an openvpn log line containing
    one cannot split a frame in two. default=json_default is what lets `dump`
    cross the wire at all -- its output carries datetime objects, which plain
    json.dumps refuses.
    """
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False, default=json_default) + "\n"


def request(request_id, method, params=None):
    return {"id": request_id, "method": method, "params": params or {}}


def ok(request_id, result):
    return {"id": request_id, "ok": True, "result": result}


def fail(request_id, code, message, hint=""):
    return {"id": request_id, "ok": False,
            "error": {"code": code, "message": message, "hint": hint}}


def event(payload):
    return {"event": payload}


def decode(line):
    """A line from the wire -> a dict. Raises FrameError on anything else."""
    if len(line) > MAX_LINE:
        raise FrameError("frame too large (%d characters)" % len(line))
    try:
        frame = json.loads(line)
    except ValueError as exc:
        raise FrameError("not JSON: %s" % exc) from None
    if not isinstance(frame, dict):
        raise FrameError("frame is %s, not an object" % type(frame).__name__)
    return frame


def decode_request(line):
    """-> (id, method, params). Raises FrameError if it is not a request."""
    frame = decode(line)
    if "method" not in frame:
        raise FrameError("no method")
    method = frame["method"]
    if not isinstance(method, str):
        raise FrameError("method is not a string")
    params = frame.get("params", {})
    if not isinstance(params, dict):
        raise FrameError("params is not an object")
    return frame.get("id"), method, params


REDACTED = "[redacted]"


def scrub(value, secrets):
    """Replace every secret anywhere in a nested structure, without mutating the input.

    Nothing leaves the daemon without passing through here. The daemon is the only
    process holding both the password and the OpenVPN private key, and its clients
    are unprivileged.

    Three limits worth knowing. Values that are neither text nor a container -- a bare
    JSON number, say -- pass through untouched, so a numeric secret must be embedded
    in a string to be caught. And two *distinct* secrets that overlap in the text
    without one containing the other can leave a fragment of the loser behind; the
    daemon holds one secret at a time, which is why that is acceptable here. Finally,
    a secret used as a dict key collapses to the marker, so two such keys collide and
    one entry is lost; hiding too much is the safe direction, and this protocol's
    keys are fixed field names, which is why that is acceptable.
    """
    live = []
    for secret in secrets:
        if not secret:
            continue
        if isinstance(secret, (bytes, bytearray)):
            secret = secret.decode("utf-8", "replace")
        live.append(str(secret))
    # Longest first so the alternation prefers the longer of two overlapping secrets,
    # and tie-broken by value so behaviour does not depend on set iteration order.
    # One re.sub pass never rescans what it has already replaced.
    ordered = sorted(set(live), key=lambda s: (-len(s), s))
    pattern = re.compile("|".join(re.escape(s) for s in ordered)) if ordered else None

    def clean(text):
        if "PRIVATE KEY" in text:
            return REDACTED
        return pattern.sub(REDACTED, text) if pattern is not None else text

    def walk(node):
        if isinstance(node, str):
            return clean(node)
        if isinstance(node, (bytes, bytearray)):
            # Not JSON-serialisable anyway, and bytes is how key material arrives
            # from a subprocess read without text=True.
            return clean(node.decode("utf-8", "replace"))
        if isinstance(node, dict):
            # A key that is itself a secret collapses to the marker, so two such
            # keys would collide and one entry would be lost. Hiding too much is
            # the safe direction, and this protocol's keys are fixed field names.
            return {(clean(key) if isinstance(key, str) else key): walk(item)
                    for key, item in node.items()}
        if isinstance(node, (list, tuple)):
            return [walk(item) for item in node]
        return node

    return walk(value)

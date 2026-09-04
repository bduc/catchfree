"""The wire format, and the scrub that runs before anything leaves the process.

Newline-delimited JSON, one frame per line. Kept apart from daemon.py so the
framing can be tested without a socket, and so exactly one module decides what a
frame looks like.
"""

import json

# A fleet of a few hundred devices serialises to roughly 100 KB, so a megabyte is
# generous. The cap exists because an unprivileged client is on the other end and
# must not be able to make the daemon buffer without limit.
MAX_LINE = 1 << 20


class FrameError(Exception):
    """A line that is not a frame we can act on."""


def encode(obj):
    """One frame, newline-terminated.

    json.dumps escapes newlines inside strings, so an openvpn log line containing
    one cannot split a frame in two.
    """
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False) + "\n"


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
    """
    # Longest first: when one secret is a prefix of another, replacing the short one
    # first leaves the tail of the long one in the clear.
    live = sorted({str(s) for s in secrets if s}, key=len, reverse=True)

    def clean(text):
        if "PRIVATE KEY" in text:
            return REDACTED
        for secret in live:
            text = text.replace(secret, REDACTED)
        return text

    def walk(node):
        if isinstance(node, str):
            return clean(node)
        if isinstance(node, (bytes, bytearray)):
            # Not JSON-serialisable anyway, and bytes is how key material arrives
            # from a subprocess read without text=True.
            return clean(node.decode("utf-8", "replace"))
        if isinstance(node, dict):
            return {(clean(key) if isinstance(key, str) else key): walk(item)
                    for key, item in node.items()}
        if isinstance(node, (list, tuple)):
            return [walk(item) for item in node]
        return node

    return walk(value)

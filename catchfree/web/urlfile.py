"""Where a running `catchfree web --daemon` publishes itself.

A detached server has no terminal to print its URL to, and `--open`/`--stop`
are separate invocations of this program with no memory of the first one's
argv or environment. This file is the only channel between them: it is
written once, when the server starts serving, and removed once it stops.

    Path:  $XDG_RUNTIME_DIR/catchfree/web.json, or a per-uid fallback under
           the system temp directory when XDG_RUNTIME_DIR is unset.
    Perms: the directory 0700, the file 0600, both by explicit chmod --
           os.makedirs's and os.open's own `mode` arguments are masked by
           the umask before the kernel applies them, so the only way to be
           sure is to chmod after creation, unconditionally, trusting
           nothing the umask might have done.
    Contents: {"origin": "http://127.0.0.1:<port>", "token": "<token>",
               "pid": <int>}. "origin" carries no token -- url() below joins
               them -- so a listing of this directory (which nothing but its
               owner can produce anyway) does not itself show the capability
               in a way a careless `cat` of the wrong file would.

XDG_RUNTIME_DIR is the right home for this: user-only, tmpfs, and cleared at
logout, so the token in this file cannot outlive the login session it was
minted for, let alone survive a reboot on disk. It is the same token
server.py already refuses to write anywhere else (see its module docstring,
point 2) -- this is not a second, weaker copy of that rule, it is the one
deliberate exception, scoped as tightly as the rest of the token's lifetime
already is.

Staleness -- a file whose pid is no longer running, left behind by a `kill
-9`, an OOM kill, or a crash before cleanup ran -- is decided in exactly one
place, find_running(), so `--daemon` and `--open` can never disagree about
whether a server is "really" up.
"""

import json
import os
import tempfile
import urllib.parse

FILENAME = "web.json"


def runtime_dir():
    """$XDG_RUNTIME_DIR/catchfree, or a uid-scoped fallback under the temp dir.

    The fallback is scoped by uid for the same reason the primary path is
    user-only: an unscoped path under a shared, world-writable /tmp would
    let another local user pre-create it, race the mkdir, or simply read a
    file dropped there before this process gets to chmod it.
    """
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base:
        base = os.path.join(tempfile.gettempdir(), "catchfree-%d" % os.getuid())
    return os.path.join(base, "catchfree")


def path():
    return os.path.join(runtime_dir(), FILENAME)


def write(origin, token, pid):
    """Publish a running server. Returns the path written.

    Called once, by the server that just bound its socket -- never by a
    caller that only wants to read it. The file is written with an
    already-restrictive mode at creation (0600) and then chmod'd again
    anyway, and the same for the directory (0700): see the module docstring
    for why the second step is not redundant.
    """
    directory = runtime_dir()
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, 0o700)
    target = os.path.join(directory, FILENAME)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"origin": origin, "token": token, "pid": pid}, fh)
    os.chmod(target, 0o600)
    return target


def read():
    """The published fields, or None if there is nothing there to read.

    Never raises: a missing file, a half-written one from a process that
    crashed mid-write, or a stray non-JSON file all answer None the same
    way, because every caller's next move is identical for all three --
    "there is no server to talk to here".
    """
    try:
        with open(path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not all(key in data for key in ("origin", "token", "pid")):
        return None
    return data


def remove():
    """Idempotent: removing a file that is already gone is not an error."""
    try:
        os.remove(path())
    except OSError:
        pass


def _alive(pid):
    """Whether `pid` names a process we could plausibly signal.

    ProcessLookupError is the only unambiguous "gone". Anything else --
    PermissionError (exists, owned by someone else, which cannot happen for
    a file only this user could have written), or any other OSError -- is
    treated as "assume alive": a transient error here must never cause a
    live server's own file to be deleted out from under it.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def find_running():
    """The published server, if one is genuinely still running -- else None.

    The one place staleness is decided. A file whose pid is dead is cleaned
    up here, on the spot, so it can never block a fresh `--daemon` start and
    `--open`/`--stop` never have to make this call themselves.
    """
    data = read()
    if data is None:
        return None
    if not _alive(data.get("pid")):
        remove()
        return None
    return data


def url(record):
    """The one-time URL a published record's origin and token add up to.

    Same shape as WebServer.url, reconstructed from the two halves this file
    keeps apart -- see the module docstring for why they are stored apart.
    """
    return "%s/?t=%s" % (record["origin"], urllib.parse.quote(record["token"], safe=""))

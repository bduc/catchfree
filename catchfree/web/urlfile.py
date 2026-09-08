"""Where a running background front end -- `catchfree web` or `catchfree gui`,
neither one attached to the terminal that started it -- publishes itself.

A backgrounded process has no terminal to print its URL (or its pid) to, and
`--open`/`--stop` are separate invocations of this program with no memory of
the first one's argv or environment. This file is the only channel between
them: it is written once, when the front end finishes starting, and removed
once it stops. Originally `web`'s alone (hence the still-web-shaped
docstring below); `gui` reuses every function here rather than duplicating
them, under a second filename -- see "Two front ends, one mechanism" below.

    Path:  $XDG_RUNTIME_DIR/catchfree/<name>.json, or a per-uid fallback
           under the system temp directory when XDG_RUNTIME_DIR is unset.
    Perms: the directory 0700, the file 0600, both by explicit chmod --
           os.makedirs's and os.open's own `mode` arguments are masked by
           the umask before the kernel applies them, so the only way to be
           sure is to chmod after creation, unconditionally, trusting
           nothing the umask might have done.
    Contents (web.json): {"origin": "http://127.0.0.1:<port>",
           "token": "<token>", "pid": <int>}. "origin" carries no token --
           url() below joins them -- so a listing of this directory (which
           nothing but its owner can produce anyway) does not itself show
           the capability in a way a careless `cat` of the wrong file would.
    Contents (gui.json): {"pid": <int>}. No token: see "Two front ends, one
           mechanism" below for why gui needs none.

XDG_RUNTIME_DIR is the right home for this: user-only, tmpfs, and cleared at
logout, so the token in web.json cannot outlive the login session it was
minted for, let alone survive a reboot on disk. It is the same token
server.py already refuses to write anywhere else (see its module docstring,
point 2) -- this is not a second, weaker copy of that rule, it is the one
deliberate exception, scoped as tightly as the rest of the token's lifetime
already is.

Staleness -- a file whose pid is no longer running, left behind by a `kill
-9`, an OOM kill, or a crash before cleanup ran -- is decided in exactly one
place, find_running(), so a fresh start and `--open`/`--stop` can never
disagree about whether a front end is "really" up.

TWO FRONT ENDS, ONE MECHANISM
------------------------------------------------------------------------
`web` and `gui` need the same three answers -- is one running, where, and how
do I stop it -- so they share this module rather than each growing their own
copy of "read a JSON file, distrust it, check the pid". What differs is only
the SHAPE of what gets published and how it is reached once found:

  * web.json carries a capability token, because the thing being reached is a
    loopback HTTP socket -- reachable by any local process, browser tab
    included, that can guess or read the port. The token is what makes
    reading this file (0600, owner-only) the only way in.
  * gui.json carries only a pid, because the thing being reached is a
    process, not a socket, and the kernel's own kill(2) permission check
    (same uid, or root) already restricts who can signal it. A second,
    application-level secret here would defend against nothing this file's
    own 0600 mode does not already cover -- see cmd_gui_open's docstring in
    cli.py for how "reach" is spelled for a signal rather than a request.

Every function below takes the filename to act on (default WEB_FILENAME, so
every existing web call site is unchanged); `write_gui`/`find_running_gui`/
`remove_gui` are the thin, correctly-defaulted wrappers `gui` actually calls,
so a caller reaching for "the gui one" cannot typo a filename or a set of
required keys into a bug.
"""

import json
import os
import tempfile
import urllib.parse

WEB_FILENAME = "web.json"
GUI_FILENAME = "gui.json"

# Kept for any existing caller that named it directly; every function below
# still defaults to it.
FILENAME = WEB_FILENAME

WEB_REQUIRED = ("origin", "token", "pid")
GUI_REQUIRED = ("pid",)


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


def path(filename=WEB_FILENAME):
    return os.path.join(runtime_dir(), filename)


def write(fields, filename=WEB_FILENAME):
    """Publish `fields` (a JSON-able dict) under `filename`. Returns the path
    written.

    Called once, by the front end that just finished starting -- never by a
    caller that only wants to read it. `fields` is taken whole rather than as
    named parameters: web.json and gui.json do not have the same shape (see
    the module docstring's "Two front ends, one mechanism"), and a fixed
    parameter list here would have to be the union of both, which is exactly
    the kind of "this argument means nothing for you" API this project
    avoids elsewhere. The file is written with an already-restrictive mode at
    creation (0600) and then chmod'd again anyway, and the same for the
    directory (0700): see the module docstring for why the second step is
    not redundant.
    """
    directory = runtime_dir()
    os.makedirs(directory, exist_ok=True)
    os.chmod(directory, 0o700)
    target = os.path.join(directory, filename)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(fields, fh)
    os.chmod(target, 0o600)
    return target


def write_gui(pid):
    """Publish `gui.json`: just a pid -- see the module docstring for why
    that is enough, unlike web.json's token."""
    return write({"pid": pid}, GUI_FILENAME)


def read(filename=WEB_FILENAME, required=WEB_REQUIRED):
    """The published fields, or None if there is nothing there to read.

    Never raises: a missing file, a half-written one from a process that
    crashed mid-write, or a stray non-JSON file all answer None the same
    way, because every caller's next move is identical for all three --
    "there is no front end to talk to here". `required` is the set of keys
    that must be present for the record to count -- web.json's three, or
    gui.json's one -- so a corrupt or truncated file the JSON parser still
    happens to accept is not treated as a running front end either.
    """
    try:
        with open(path(filename), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if not all(key in data for key in required):
        return None
    return data


def remove(filename=WEB_FILENAME):
    """Idempotent: removing a file that is already gone is not an error."""
    try:
        os.remove(path(filename))
    except OSError:
        pass


def remove_gui():
    return remove(GUI_FILENAME)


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


def find_running(filename=WEB_FILENAME, required=WEB_REQUIRED):
    """The published front end, if one is genuinely still running -- else None.

    The one place staleness is decided. A file whose pid is dead is cleaned
    up here, on the spot, so it can never block a fresh start and
    `--open`/`--stop` never have to make this call themselves.
    """
    data = read(filename, required=required)
    if data is None:
        return None
    if not _alive(data.get("pid")):
        remove(filename)
        return None
    return data


def find_running_gui():
    return find_running(GUI_FILENAME, required=GUI_REQUIRED)


def url(record):
    """The one-time URL a published record's origin and token add up to.

    Same shape as WebServer.url, reconstructed from the two halves this file
    keeps apart -- see the module docstring for why they are stored apart.
    """
    return "%s/?t=%s" % (record["origin"], urllib.parse.quote(record["token"], safe=""))

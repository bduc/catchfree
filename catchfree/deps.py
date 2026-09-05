"""The shape of "can this optional front-end run", shared across front-ends.

Stdlib only, and deliberately ignorant of pywebview, GTK, or any other
specific dependency. `catchfree/gui/app.py` owns the actual pywebview/GTK
probes -- they need third-party imports, which only that module is allowed --
and a later text UI will own its own, equally specific, probes. This module
holds only what every optional front-end's `--check` needs in common: one
requirement is a name, whether it is satisfied, and, if not, the exact
command that fixes it. Keeping that shape here, instead of copied into each
front-end, means `--check` means the same thing and reads the same way on
every front-end this project ever adds -- including the one that does not
exist yet, which is the whole reason this is its own module instead of living
inside `catchfree/gui/app.py`.
"""


def requirement(name, ok, fix):
    """One line of a dependency report. `fix` is ignored (but kept) when `ok`."""
    return {"name": name, "ok": ok, "fix": fix}


def format_report(requirements):
    """requirements -> (all_ok, human text) for a `--check` flag to print.

    Every requirement is listed, satisfied or not -- unlike `explain_missing`
    below, which is for the terser message an ordinary (non-`--check`) run
    prints on failure. This is the fuller one: "what a bug report should
    paste" (see the gui subcommand's own docstring) means the passing checks
    matter too, not just the failing ones.
    """
    lines = []
    all_ok = True
    for req in requirements:
        mark = "ok" if req["ok"] else "MISSING"
        lines.append("  [%-7s] %s" % (mark, req["name"]))
        if not req["ok"]:
            lines.append("            fix: %s" % req["fix"])
            all_ok = False
    lines.append("ready to start." if all_ok else "cannot start yet -- see the fix(es) above.")
    return all_ok, "\n".join(lines)


def explain_missing(requirements):
    """The unsatisfied requirements only, one line each, for a short failure message.

    `None` when every requirement is satisfied -- there is nothing to explain,
    and a caller should not be printing a "missing" message at all in that
    case.
    """
    missing = [req for req in requirements if not req["ok"]]
    if not missing:
        return None
    lines = ["not available yet:"]
    for req in missing:
        lines.append("  - %s: %s" % (req["name"], req["fix"]))
    return "\n".join(lines)

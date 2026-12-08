"""What a close says from the scripts that read the run back."""
from __future__ import annotations

import re
from pathlib import Path

from council.commands import cli, resolve, script
from council.records import audit_file, closing, events, stages, usage


def claims_note(run: Path, status: str) -> None:
    """A complete close of a synthesis run builds its claim index itself (D44), so the audit reads it current; one
    that can't be built is one warning, naming the command that says why."""
    todo = closing.claim_index(run) if status == "complete" else ""
    if todo == "orphan":
        cli.warn("council: the claim index has no synthesis beside it to be built from — write the run's synthesis, "
                 "then council evidence check --run %s" % run.name)
    if todo != "build":
        return
    code, _, _ = script.captured("evidence", ["build", "--run", run.as_posix()])
    if code:
        cli.warn("council: the claim index could not be built — council evidence check --run %s names each problem"
                 % run.name)


def audit(run: Path) -> None:
    """The audit at the close, kept as audit.md: its verdict line and every FAIL line, on stdout."""
    code, out, err = script.captured("audit", ["--run", run.as_posix(), "--at-close", "--save"])
    lines = (out + err).split("\n")
    if code > 1:
        last = [line for line in lines if line.split()][-1:]
        cli.say("audit: could not read the run back (%s) — council run audit --run %s" % ("".join(last), run.name))
        return
    total = [line for line in lines if re.match("[0-9]+ failed, ", line)][-1:] or ["no verdict line"]
    fails = [line for line in lines if line.startswith("  FAIL  ")]
    lost = "".join([" (%s)" % line for line in lines if line.startswith("Not saved: ")][-1:])
    where = ("every item, kept: " + audit_file.path(run).as_posix() if any(line.startswith("Saved: ") for line in lines)
             else "every item: council run audit --run %s%s" % (run.name, lost))
    cli.say("audit: %s — %s%s" % (total[0], "tell the user each FAIL below, in plain words; " if fails else "", where))
    for line in fails:
        cli.say(line)


def chair(run: Path) -> int | None:
    """The Chair's own tokens from the session transcript, and beside them the method its mode loads (its one page),
    as a run.chair_usage event and one line; else nothing. The figure when it is whole (no session went unread), which
    a complete close adds to the project's history (D84); else None."""
    code, out, _ = script.captured("chair_usage", ["--run", run.as_posix()])
    said = re.fullmatch("tokens=([0-9]+);calls=([0-9]+);basis=(complete|partial)", out.rstrip("\n"))
    if code or not said:
        return None
    tokens, calls, basis = said.groups()
    mode = resolve.field(run, "mode")
    method = stages.method_bytes(mode)
    try:
        events.append(run, "run.chair_usage", "chair", tokens,
                      "calls=%s;basis=%s;method_bytes=%d" % (calls, basis, method))
    except events.EventError as failure:
        cli.warn("council: %s" % failure)
        return None
    loaded = "%s's one page" % mode                      # every mode's method is its page (D47, D76)
    cli.say("the Chair's own work: %s%s tokens over %s model call%s (its context's growth, from the session "
            "transcript; not in the agents' figures) · method load: %s bytes (%s)"
            % ("at least " * (basis == "partial"), usage.token_text(int(tokens)), calls, "s" * (calls != "1"),
               format(method, ","), loaded))
    return int(tokens) if basis == "complete" else None

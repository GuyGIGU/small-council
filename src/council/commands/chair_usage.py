"""The Chair's own tokens for a council run, read from the session transcripts. Read-only.

    python src/council/commands/script.py chair_usage --run <run folder> [--transcript <session .jsonl>]

Seats record what each agent used; the Chair's own reading and judging never had a record. Claude Code
writes every main-thread model call to the session's .jsonl with its usage. A call's context is its new
input plus its cache reads and cache writes. This adds up how much the Chair's context grew while the run
was open (its events' open/resume to pause/close spans; an open span runs to now): for each call inside a
span, its context less the call before it, when that is more. That is the measure an agent's figure uses
(its final context size), so the two compare. A cache rebuilt after an idle gap moves tokens from reads to
writes and adds nothing; a compaction shrinks the context and adds nothing until it grows again.

Each call is counted once (the transcript repeats a call's usage on every block it wrote). Agents' calls
(sidechains) and Claude Code's <synthetic> entries (all-zero usage, no model call) are left out. The sessions read
are the one the run's state names and each one a resume came from (its run.resumed event's was=); with
--transcript, that file alone.

Prints one line, tokens=<n>;calls=<n>;basis=<complete|partial>, and exits 0; partial means a session the
run was driven from had no transcript to read (or a resume from before was= was recorded), so the figure
is a floor. Exits 3 with the reason on stderr when there is nothing to read; 2 when the run can't be read.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from council.clock import iso_moment
from council.commands.audit import Span, find_transcript, spans, transcript_lines
from council.commands.audit_checks import Run
from council.records import paths
from council.records.models import INHERIT, ORDER

SIZES = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def calls_of(path: Path) -> list[tuple[datetime, int]]:
    """The main thread's model calls in time order, once each: [(time, context size)]."""
    seen, calls = set(), []
    for line in transcript_lines(path):
        if line.get("type") != "assistant":
            continue
        message = line.get("message") if isinstance(line.get("message"), dict) else {}
        usage = message.get("usage") if isinstance(message.get("usage"), dict) else None
        key = message.get("id") or line.get("requestId")
        stamp = line.get("timestamp")
        when = iso_moment(stamp) if isinstance(stamp, str) else None
        if usage is None or not isinstance(key, str) or when is None or key in seen:
            continue
        seen.add(key)
        size = sum(value for value in map(usage.get, SIZES) if isinstance(value, int) and value > 0)
        # Claude Code's <synthetic> entries (an interrupted or failed turn) carry all-zero usage: no model
        # call ran, and as a baseline it would count the next call's whole context as growth.
        if size and message.get("model") != "<synthetic>":
            calls.append((when, size))
    calls.sort(key=lambda c: c[0])
    return calls


def session_model(session: str) -> str:
    """The model the session's latest main-thread call ran on, by its family (fable, opus, sonnet, haiku) as the
    `- models:` line names one, else its own id; inherit when the session has no transcript or no such call (D84)."""
    found, said = find_transcript(session), ""
    try:
        for line in transcript_lines(found) if found is not None else []:
            message = line.get("message") if isinstance(line.get("message"), dict) else {}
            model = message.get("model")
            if line.get("type") == "assistant" and isinstance(model, str) and model != "<synthetic>":
                said = model.lower()
    except OSError:
        said = ""
    family = [name for name in ORDER if name in said]
    if family:
        return family[0]
    return said if re.fullmatch(r"[a-z][a-z0-9._-]*", said) else INHERIT


def growth(calls: list[tuple[datetime, int]], opened: list[Span]) -> tuple[int, int]:
    now = datetime.now(timezone.utc)
    total = count = 0
    before = 0
    for when, size in calls:
        # A second of slack each side: the helper's event times have whole seconds, the transcript's don't.
        if any(start - timedelta(seconds=1) <= when <= (end or now) + timedelta(seconds=1) for start, end in opened):
            total += max(0, size - before)
            count += 1
        before = size
    return total, count


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="The Chair's own tokens for a council run (read-only).")
    parser.add_argument("--run", required=True, type=Path)
    parser.add_argument("--transcript", type=Path, help="the Claude Code session .jsonl that drove the run")
    args = parser.parse_args(argv)
    if not paths.is_run(args.run, refuse_links=False):
        print("chair usage: not a run folder: {}".format(args.run), file=sys.stderr)
        return 2
    run = Run(args.run)
    opened = spans(run)
    if not opened:
        print("chair usage: the run has no open span in its events", file=sys.stderr)
        return 3
    partial = False
    if args.transcript is not None:
        files = [args.transcript] if args.transcript.is_file() else []
    else:
        sessions = [run.field("session")]
        for event in run.of_type("run.resumed"):
            was = re.search(r"(?:^|;)was=([^;]*)", event.get("detail") or "")
            if was is None or not was.group(1):
                partial = True                     # resumed before was= was recorded, or from no session: unknown
            elif was.group(1) and was.group(1) not in sessions:
                sessions.append(was.group(1))
        files = []
        for session in [s for s in sessions if s]:
            found = find_transcript(session)
            if found is None:
                partial = True
            else:
                files.append(found)
    total = count = 0
    for path in files:
        try:
            tokens, calls = growth(calls_of(path), opened)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            print("chair usage: cannot read {}: {}".format(path, exc), file=sys.stderr)
            partial = True
            continue
        total, count = total + tokens, count + calls
    if not count:
        print("chair usage: no model call of the Chair's inside the run's spans", file=sys.stderr)
        return 3
    print("tokens={};calls={};basis={}".format(total, count, "partial" if partial else "complete"))
    return 0


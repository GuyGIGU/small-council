"""What a build's tasks took, measured at its complete close (D81): each task's tokens (every builder on its seat, all
rounds, by the per-seat rule, usage.seat_list) and minutes (each builder's start to the finish that follows it, in the
event stream), and the median of the tasks that have a figure. They go to the config's `- estimates:` line, as its
builder= role, and its `- tasks take:` line, where the next build's quote reads them. No figure: nothing is written
and nothing said."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from council import clock
from council.commands import build_seat, cli
from council.records import config, events, usage

if TYPE_CHECKING:
    from datetime import datetime

WHOLE = ("reported", "corrected")                       # a seat's tokens in full: not partial, pending or unknown
FINISHED = ("done", "failed", "blocked", "skipped")


def tokens(run: Path) -> list[int]:
    """Each build seat's tokens, every builder on it summed, where the record holds the whole figure."""
    return [seat["tokens"] for seat in usage.seat_list(run) if build_seat.SEAT.fullmatch(seat["slug"])
            and seat["tokens"] is not None and seat["tokens_basis"] in WHOLE]


def minutes(run: Path) -> list[float]:
    """Each build seat's minutes: from each start (running, after any other state) to the finish that follows it,
    summed over its builders. A start with no finish counts nothing; a run with no event stream has no figure."""
    if not events.path(run).is_file():
        return []
    took: dict[str, float] = {}
    since: dict[str, datetime | None] = {}
    for row in (row + [""] * 7 for row in events.table(run).rows):
        if row[3] != "seat.updated" or not build_seat.SEAT.fullmatch(row[4]):
            continue
        slug, at = row[4], clock.utc_moment(row[2])
        if row[5] == "running" and slug not in since:
            since[slug] = at
        elif row[5] in FINISHED and slug in since:
            start = since.pop(slug)
            if start is not None and at is not None and at >= start:
                took[slug] = took.get(slug, 0.0) + (at - start).total_seconds() / 60
    return list(took.values())


def median(values: list) -> float | None:
    """The middle figure (the mean of the two middle ones for an even count); None for none."""
    ordered, n = sorted(values), len(values)
    if not n:
        return None
    return float(ordered[n // 2]) if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0


def with_builder(found: config.Pref | None, figure: str, date: str) -> str:
    """The `- estimates:` line's value with builder=<figure> in place of its builder= piece (first, when it had none),
    every other role as written, and when the figure was measured."""
    mine, out, placed = "builder=" + figure, [], False
    for piece in (p.strip(" \t") for p in (found.said if found else "").split(",")):
        if not piece:
            continue
        if piece.partition("=")[0].strip(" \t").lower() != "builder":
            out.append(piece)
        elif not placed:
            out.append(mine)
            placed = True
    return ", ".join(out if placed else [mine] + out) + " (builder measured %s)" % date


def record(run: Path, home: str) -> str:
    """Write this build's measured figures into the config; the line the close says, '' when nothing was measured
    (or there is no config to write)."""
    per_task, per_minute = median(tokens(run)), median(minutes(run))
    if (per_task is None and per_minute is None) or not config.path(home).is_file():
        return ""
    date, said = clock.now_date(), []
    try:
        if per_task is not None:
            k = min(max(int(per_task + 500) // 1000, 1), config.MAX_PER_WORKER // 1000)
            config.put(home, "estimates", with_builder(config.pref(home, "estimates", empty=True), "%dk" % k, date),
                       at_end=True)
            said.append("%dk tokens" % k)
        if per_minute is not None:
            m = min(max(int(per_minute + 0.5), 1), config.MAX_MINUTES)
            config.put(home, config.TASKS_TAKE, "%d min (measured %s)" % (m, date), after=config.CHECKS_TAKE,
                       at_end=True)
            said.append("%d minutes" % m)
    except OSError:
        cli.warn("council: this build's measured figures were not written: %s can't be written" % config.path(home))
        return ""
    return "council: the next build's quote uses about %s a task, measured on this build" % " and ".join(said)

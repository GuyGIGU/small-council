"""What a build's tasks took, measured at its complete close (D81): each task's tokens (every builder on its seat, all
rounds, by the per-seat rule, usage.seat_list) and minutes (each builder's start to the finish that follows it, in the
event stream), and the builder model it ran on (its plan row, else inherit). They are added to the council home's
build-pace.tsv (the last 20 tasks per model), and that model's pooled tasks give the config's figures: the median as
the `- estimates:` line's builder= role and the `- tasks take:` line, the 80th percentile as what a task could reach,
both noted with the model, where the next build's quote reads them. A fix-mode build (its input a review) and a build
with no figure write nothing and say nothing."""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import TYPE_CHECKING

from council import clock
from council.commands import build_seat, cli, resolve
from council.records import config, events, models, pace_file, plan, tasks, usage

if TYPE_CHECKING:
    from datetime import datetime

WHOLE = ("reported", "corrected")                       # a seat's tokens in full: not partial, pending or unknown
FINISHED = ("done", "failed", "blocked", "skipped")
_COMMENT = re.compile(r"<!--|(?:\A|[ \t])#")             # where a line's comment starts, as config.pref_of cuts it
_NOTES = re.compile(r"(?:[ \t]*\([^()]*\))*[ \t]*\Z")    # the `(note)`s a value ends with
_MEASURED = re.compile(r"[ \t]*\(builder measured[^()]*\)")


def tokens(run: Path) -> dict[str, int]:
    """Each build seat's tokens, every builder on it summed, where the record holds the whole figure."""
    return {seat["slug"]: seat["tokens"] for seat in usage.seat_list(run) if build_seat.SEAT.fullmatch(seat["slug"])
            and seat["tokens"] is not None and seat["tokens_basis"] in WHOLE}


def minutes(run: Path) -> dict[str, float]:
    """Each build seat's minutes: from each start (running, after any other state) to the finish that follows it,
    summed over its builders. A start with no finish counts nothing; a run with no event stream has no figure."""
    if not events.path(run).is_file():
        return {}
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
    return took


def model_of(run: Path, slug: str, home: str | Path | None = None) -> str:
    """The builder model a task ran on: its plan row's (`seat task-<n> model`), else the config's `- models: builder=`
    (the build page dispatches builders on it), else inherit, the session's model, which no record names."""
    said = plan.keyed(plan.text(run)).get(("seat", slug, "model"), "").strip(" \t").lower()
    if re.fullmatch(r"[a-z][a-z0-9._-]*", said):
        return said
    return models.models(home).builder if home is not None else models.INHERIT


def fix_mode(run: Path) -> bool:
    """A build whose input is a review: its tasks are fixes, which say nothing of what a plan's task takes."""
    named = resolve.field(run, "input").replace("\\", "/").rstrip("/")
    return named.rsplit("/", 2)[-2:-1] == ["reviews"]


def median(values: list) -> float | None:
    """The middle figure (the mean of the two middle ones for an even count); None for none."""
    ordered, n = sorted(values), len(values)
    if not n:
        return None
    return float(ordered[n // 2]) if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2.0


def reach(values: list) -> float | None:
    """What a task could reach: the 80th percentile, by nearest rank; None for none."""
    ordered = sorted(values)
    return float(ordered[max(math.ceil(0.8 * len(ordered)) - 1, 0)]) if ordered else None


def with_builder(written: str, figure: str, note: str) -> str:
    """The `- estimates:` line's value (as written after its colon) with builder=<figure> in place of its builder=
    piece (first, when it had none), every other role as written, the earlier measured note replaced by
    `(builder measured <note>)`, and the owner's own `(note)` and comment kept after it."""
    cut = _COMMENT.search(written)
    body, comment = (written[:cut.start()], written[cut.start():]) if cut else (written, "")
    body = _MEASURED.sub("", body)
    notes = _NOTES.search(body)
    core, kept = body[:notes.start()], body[notes.start():].rstrip(" \t")
    mine, out, placed = "builder=" + figure, [], False
    for piece in (p.strip(" \t") for p in core.split(",")):
        if not piece:
            continue
        if piece.partition("=")[0].strip(" \t").lower() != "builder":
            out.append(piece)
        elif not placed:
            out.append(mine)
            placed = True
    said = ", ".join(out if placed else [mine] + out) + " (builder measured %s)" % note + kept
    return said + ("" if not comment or comment[0] in " \t" else " ") + comment.rstrip(" \t")


def _kilo(value: float) -> int:
    return min(max(int(value + 500) // 1000, 1), config.MAX_PER_WORKER // 1000)


def _whole(value: float) -> int:
    return min(max(int(value + 0.5), 1), config.MAX_MINUTES)


def _write(home: str, pooled: list, model: str, date: str) -> list[str]:
    """The pooled tasks' figures into the config; the words the close says of each."""
    spent = [row.tokens for row in pooled if row.tokens is not None]
    took = [row.minutes for row in pooled if row.minutes is not None]
    said = []
    if spent:
        k, most = _kilo(median(spent)), _kilo(reach(spent))
        note = "%s on %s, could reach %dk" % (date, model, most)
        config.put(home, "estimates", with_builder(config.written(home, "estimates"), "%dk" % k, note), at_end=True)
        said.append("%dk tokens (could reach %dk)" % (k, most))
    if took:
        m, most = _whole(median(took)), _whole(reach(took))
        config.put(home, config.TASKS_TAKE, "%d min (measured %s on %s, could reach %d)" % (m, date, model, most),
                   after=config.CHECKS_TAKE, at_end=True)
        said.append("%d minute%s" % (m, "" if m == 1 else "s"))
    return said


def record(run: Path, home: str) -> str:
    """Add this build's tasks to build-pace.tsv and write its model's pooled figures into the config; the line the
    close says, '' when nothing was written (fix mode, no figure, or no config)."""
    spent, took = tokens(run), minutes(run)
    slugs = sorted(set(spent) | set(took), key=lambda slug: tasks.number(slug) or 0)
    if not slugs or fix_mode(run) or not config.path(home).is_file():
        return ""
    date = clock.now_date()
    new = [pace_file.Row(date, run.name, slug, model_of(run, slug, home), spent.get(slug), took.get(slug))
           for slug in slugs]
    ran = [row.model for row in new]
    model = max(reversed(ran), key=ran.count)                # the model most of its tasks ran on
    try:
        pooled = pace_file.pooled(pace_file.add(home, new), pace_file.BUILDER, model)
        said = _write(home, pooled, model, date)
    except OSError:
        cli.warn("council: this build's measured figures were not written: %s or %s can't be written"
                 % (config.path(home), pace_file.path(home)))
        return ""
    return ("council: the next build's quote uses about %s a task on %s, from %d task%s"
            % (" and ".join(said), model, len(pooled), "" if len(pooled) == 1 else "s"))

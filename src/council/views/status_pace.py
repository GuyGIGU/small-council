"""How far a build is and about how long is left, for `council status` and `--line` (D81): its build seats (task-<n>,
the plan's and the seats' own) and how many are finished (done, or blocked; a NEEDS: stop is not done), then the
time left. With the config's `- tasks take:` minutes, measured on the builder model the config names now (or written
by hand), each task left at those minutes, which hold the builder's own checks, and `- checks take:` once at the end
(and once more before the first change, while preparing); without them, each task at 25 minutes plus the checks.
With `- builders at once:` above 1 (D82) the tasks are counted by waves, the tasks that build together by
records.waves' rule, each wave at the task minutes plus the checks once on the joined tree. Then about 15 minutes for
the reader and the runner, as council-implement's quote counts it (section 1, step 6)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from council.records import config, models, pace_file, paths, seat_write, tasks, waves

TASK_MINUTES = 25        # a task's minutes until a build's close measures them (council-implement, section 1)
PAIR_MINUTES = 15        # the reader and the runner on the whole change
PHASES = ("prepare", "build")


def _task(slug: str) -> bool:
    return slug.startswith("task-") and tasks.number(slug) is not None


def _finished(seat: dict[str, Any]) -> bool:
    """A task off the list: built (done, but not a NEEDS: stop that waits on the owner), or blocked."""
    return seat["state"] == "blocked" or (seat["state"] == "done" and not seat_write.needs(seat.get("note", "")))


def task_minutes(home: str | Path) -> int | None:
    """The config's `- tasks take:` minutes when they stand for the builders this build runs: measured on the
    config's builder model, or with no model named; None otherwise (not measured, or measured on another model)."""
    on = pace_file.measured_on(config.checks_measured(home, config.TASKS_TAKE))
    return config.checks_take(home, config.TASKS_TAKE) if on in ("", models.models(home).builder) else None


def left(snap: dict[str, Any], home: str | Path, open_run: bool, phase: str) -> dict[str, int] | None:
    """{done, total, minutes} for an open build at its tasks; None for any other run or a build with no task seats."""
    if not open_run or snap["run"].get("mode") != "council-implement" or phase not in PHASES:
        return None
    seats = {seat["slug"]: seat for seat in snap["seats"] if _task(seat["slug"])}
    planned = {slug for slug, info in snap["plan"].get("seats", {}).items()
               if _task(slug) and info.get("disposition") == "selected"}
    every = {slug for slug in planned | set(seats) if seats.get(slug, {}).get("state") != "skipped"}
    if not every:
        return None
    done = sum(1 for slug in every if slug in seats and _finished(seats[slug]))
    each, checks = task_minutes(home), config.checks_take(home) or 0
    runs = _waves(snap, home, every, seats)
    if runs is not None:
        time = runs * ((each or TASK_MINUTES) + checks)
    elif each:
        time = (len(every) - done) * each + checks * (2 if phase == "prepare" else 1)
    else:
        time = (len(every) - done) * (TASK_MINUTES + checks)
    return {"done": done, "total": len(every), "minutes": time + PAIR_MINUTES}


def _waves(snap: dict[str, Any], home: str | Path, every: set, seats: dict[str, dict[str, Any]]) -> int | None:
    """The waves still to run, when more than one builder works at once and the plan's tasks read; else None (the
    tasks are counted one by one)."""
    limit = waves.builders_at_once(home)
    run = snap["run"].get("path")
    if limit == 1 or not run:
        return None
    _, plan = tasks.source(run)
    found = [task for task in (tasks.read(paths.text_of(plan)) if plan else []) if "task-%d" % task.number in every]
    if not found:
        return None
    finished = [tasks.number(slug) for slug in every if slug in seats and _finished(seats[slug])]
    return waves.left(found, finished, limit)

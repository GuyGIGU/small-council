"""How far a build is and about how long is left, for `council status --line` (D81): its build seats (task-<n>, the
plan's and the seats' own) and how many are done, then the tasks left at the config's `- tasks take:` minutes (25
until this project's builds are measured), each with `- checks take:` when measured, plus about 15 minutes for the
reader and the runner."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from council.records import config, tasks

TASK_MINUTES = 25        # a task's minutes until a build's close measures them (council-implement, section 1)
PAIR_MINUTES = 15        # the reader and the runner on the whole change
PHASES = ("prepare", "build")


def _task(slug: str) -> bool:
    return slug.startswith("task-") and tasks.number(slug) is not None


def left(snap: dict[str, Any], home: str | Path, open_run: bool, phase: str) -> dict[str, int] | None:
    """{done, total, minutes} for an open build at its tasks; None for any other run or a build with no task seats."""
    if not open_run or snap["run"].get("mode") != "council-implement" or phase not in PHASES:
        return None
    state = {seat["slug"]: seat["state"] for seat in snap["seats"] if _task(seat["slug"])}
    planned = {slug for slug, info in snap["plan"].get("seats", {}).items()
               if _task(slug) and info.get("disposition") == "selected"}
    every = {slug for slug in planned | set(state) if state.get(slug) != "skipped"}
    if not every:
        return None
    done = sum(1 for slug in every if state.get(slug) == "done")
    each = (config.checks_take(home, config.TASKS_TAKE) or TASK_MINUTES) + (config.checks_take(home) or 0)
    return {"done": done, "total": len(every), "minutes": (len(every) - done) * each + PAIR_MINUTES}

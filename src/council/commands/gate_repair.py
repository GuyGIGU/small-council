"""A build's gate result is its own repair record (references/run/repair-loop.md): a failure is an attempt on the
current task, and the pass of a gate whose trail is open closes it — recorded here, so the stop after three
failures holds without a separate command. The gate's exit code never depends on this.

The repair loop itself is commands/repair_trail.py, run here through council.commands.script."""
from __future__ import annotations

import re
from pathlib import Path

from council.commands import cli, resolve
from council.records import config, repairs, seats


def run_quietly(action: str, task: str, gate: str | None, run: str, copy: str = "") -> tuple[int, str]:
    """One `repair <action> <task> [<gate>] --run <run> [--copy <seat>]`, with what it printed kept as the helper's
    $( … ) kept it: a record's refusal too (2>&1), the other actions' dropped (2>/dev/null)."""
    from council.commands import script            # loaded on use: a gate with no repair trail never needs it
    code, said, errors = script.captured("repair", [action, task] + ([gate] if gate is not None else []) + [
        "--run", run] + (["--copy", copy] if copy else []))
    return code, (said + errors if action == "record" else said).rstrip("\n")


def trail(run: str, name: str, copy: str = "") -> str:
    """One gate's trail, "<state>\\t<task>\\t<seq>": none when the run keeps none, '' when it can't be read — a
    fault of the trail's own never stops a gate (it is said once). copy: the build seat whose own copy the gate runs in
    (D82): its trail is its own, apart from the code root's and every other copy's."""
    if not repairs.kept(run):
        return "none\t-\t-"
    code, said = run_quietly("trail", name, None, run, copy)
    if code != 0:
        cli.warn("council: the repair trail could not be read, so no stop applies to gate %s — council repair check"
                 % name)
        return ""
    return said


def current_task(run: str) -> str:
    """The build task an attempt counts under, as T<n>: the task of the one build seat running (task-<n>), so an
    inserted fix task's failures are its own; else "task <n>" at the start of next:; '' when neither names one."""
    running = [found.group(1) for found in (re.fullmatch(r"task-([0-9]+)", row.get("slug", ""))
                                            for row in seats.rows(Path(run)) if row.get("state") == "running") if found]
    if len(running) == 1:
        return "T" + running[0]
    found = re.match(r"[Tt]ask[ \t\n\v\f\r]*([0-9]+)", resolve.field(Path(run), "next"))
    return "T" + found.group(1) if found else ""


def alert(run: str, words: str) -> None:
    """Tell the Chair to alert the owner, unless the config turns notifications off."""
    home = run.rsplit("/runs/", 1)[0] if "/runs/" in run else None
    if config.notifications_off(home if home is not None else _home()):
        return
    cli.warn("council: %s — send the owner the line `council status --line --run %s` prints, once, with a "
             "PushNotification tool (it may be a deferred tool: search the tools for it first)"
             % (words, run.rstrip("/").split("/")[-1]))


def _home() -> str:
    from council.records import home
    return home.council_home()


def record(run: str, name: str, code: int, gate_trail: str, same: bool, copy: str = "") -> None:
    """Record this gate's result on the build's repair trail, when it is one: never for a proof (before-,
    after-, regress-), nor a failure the baseline already had. copy: the build seat whose own copy it ran in (D82),
    whose task the attempt counts under."""
    if resolve.field(Path(run), "mode") != "council-implement" or resolve.field(Path(run), "phase") != "build":
        return
    if name.startswith(("before-", "after-", "regress-")):
        return
    state = gate_trail.split("\t", 1)[0]
    if code == 0 and state != "open":
        return
    if code != 0 and same and state != "open":
        cli.say("repair: not counted — the same tests fail as at the baseline, so this is no attempt on the task")
        return
    if not gate_trail and repairs.kept(run):
        return                                   # unreadable: trail() has said so, once
    task = _task(run, name, code, gate_trail, copy)
    if task is None:
        return
    status, said = run_quietly("record", task, name, run, copy)
    if status != 0:
        cli.say("repair: not counted — %s (council repair check)"
                % (said[len("repair: "):] if said.startswith("repair: ") else said))
        return
    cli.say(said)
    if "next stop" in said:
        alert(run, "the build is blocked: tell the user what failed and what is left")


def _task(run: str, name: str, code: int, gate_trail: str, copy: str = "") -> str | None:
    """The task id this attempt counts under (copy: the build seat whose own copy the gate ran in, whose task it is),
    or None (said) when there is none."""
    task, current = "", ("T" + copy[5:] if copy else current_task(run))
    parts = gate_trail.split("\t")
    if parts[0] in ("open", "allowed"):          # the trail's own task: a pass always closes it, and a failure
        task = parts[1] if len(parts) > 1 else ""  # counts there while the build is still on it
        if code != 0 and current and not (task == current or task.startswith(current + "-")):
            task = ""
    if task:
        return task
    if not current:
        cli.say('repair: not counted — no task id: council state next="task <n>: <title>"')
        return None
    if not repairs.kept(run):
        return current
    status, said = run_quietly("free", current, name, run, copy)
    if status != 0:
        cli.say("repair: not counted — the repair trail can't be read: council repair check")
        return None
    return said

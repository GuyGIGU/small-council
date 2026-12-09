"""The build seat (D42, D82): `task-<n>` in a council-implement run, where a builder agent edits the project code of
task n. Up to `- builders at once:` build seats may be queued or running together, each in its own copy of the project
(council copy make), when every pair of them may run together (records.waves: neither depends on the other and their
Touches share no file); with `- builders at once: 1`, or a seat in the code root, one builder at a time, as before. A
build seat does not start while a `NEEDS: fix` stop stands on its task or a task it depends on. Its `done` needs
`report-<n>.md`, unless it stopped with a `NEEDS:` line. When one starts, the files changed since the last saved round
in its root are named. It also holds the one reader of a task's stop (stop_of) and of a NEEDS: line (needs, fix_at),
which council tree, the pack and the builder's stop ask too. `council seat` and the agent gate ask it, as they ask
`rounds` for a verifier. A Solo build records no build seat, so nothing here fires for it."""
from __future__ import annotations

import re
from pathlib import Path

from council import git
from council.commands import cli, resolve, task_slice
from council.records import cells, copies, events, gates, patches, paths, report_head, seat_rows, seat_write
from council.records import seats, tasks, waves
from council.records import home as where

SEAT = re.compile(r"task-([0-9]+)")
STARTED = ("queued", "running")
STANDS, RELEASED, RESOLVED = "stands", "released", "resolved"
FINISHED = ("done", "failed", "blocked", "skipped")
LEAD, needs, fix_at = seat_write.LEAD, seat_write.needs, seat_write.fix_at     # the one NEEDS: reader (records)


def task_of(run: Path, slug: str) -> int | None:
    """The task a build seat builds; None for any other seat, and in any run that isn't a build."""
    found = SEAT.fullmatch(slug)
    if not found or resolve.field(run, "mode") != "council-implement":
        return None
    return int(found.group(1))


def start_refusal(run: Path, slug: str) -> str | None:
    """Why build seat <slug> can't start now: another build seat is queued or running and they may not work together
    (together_refusal: a seat is taken from its queued, so a second dispatch sent before the first is recorded running
    is held to the same rule), or a NEEDS: fix stop stands on its task or on a task it depends on; None when it may,
    or when <slug> is no build seat."""
    task = task_of(run, slug)
    if task is None:
        return None
    others = [(row.get("slug", ""), row.get("state", "")) for row in seats.rows(run)
              if row.get("state") in STARTED and row.get("slug") != slug and SEAT.fullmatch(row.get("slug", ""))]
    return (together_refusal(run, slug, task, others) if others else None) or task_slice.missing(run) \
        or _fix_refusal(run, slug, task) or depends_refusal(run, slug, task)


def depends_refusal(run: Path, slug: str, task: int) -> str | None:
    """Why task <task> can't start yet: a task its Depends on names was built in its own copy and recorded done, but
    its round is not joined onto the code root (done leaves it out), so its builder would not see that work (D82).
    None when no such task is: a dependency still to build, or stopped, is the Chair's call, as before."""
    _, plan = task_slice.plan_of(run)
    found = tasks.read(paths.text_of(plan)) if plan else []
    mine = next((one for one in found if one.number == task), None)
    finished = done(run) if mine else set()
    built = [number for number in (tasks.depends(mine.rows.get("depends on")) if mine else [])
             if number not in finished and seat_rows.cell(run, "task-%d" % number, "state") == "done"
             and not needs(seat_rows.cell(run, "task-%d" % number, "note"))]
    if not built:
        return None
    return ("cannot start %s — it depends on task %s, built in %s own cop%s but not joined onto the code root yet, "
            "so its builder would not see that work (D82). Join it first: %s, then queue %s"
            % (slug, ", ".join(str(number) for number in built), "its" if len(built) == 1 else "their",
               "y" if len(built) == 1 else "ies", ", ".join("council patch apply %d" % number for number in built),
               slug))


def together_refusal(run: Path, slug: str, task: int, others: list[tuple[str, str]]) -> str | None:
    """Why build seat <slug> may not work beside the build seats queued or running (others, each (slug, state)): one
    of them works in the code root, or `- builders at once:` is 1 (one builder at a time, D42); the limit is reached;
    one depends on the other or their Touches overlap (records.waves); or <slug> has no copy of its own (D82)."""
    limit = waves.builders_at_once(Path(run).parent.parent)
    rooted = next(((other, state) for other, state in others if limit == 1 or not copies.of(run, other)), None)
    if rooted:
        other, state = rooted
        return ("cannot start %s — %s is %s, and one builder at a time edits project code (D42). Wait for its line "
                "and record it (council seat %s done tokens=<n> tools=<n>, or done note=\"NEEDS: …\"); if its agent "
                "is gone, record it: council seat %s failed note=\"…\"%s" % (
                    slug, other, state, other, other, "" if limit == 1 else ". Builders work together only each in "
                    "its own copy (D82): council copy make task-<n> for every task of the wave before queuing it"))
    if len(others) >= limit:
        return ("cannot start %s — %s %s queued or running, and the config's `- builders at once: %d` lets %d build "
                "at once (D82). Wait for one's line and record it (council seat <slug> done …), then queue %s again"
                % (slug, ", ".join(other for other, _ in others), "is" if len(others) == 1 else "are", limit, limit,
                   slug))
    _, plan = task_slice.plan_of(run)
    found = tasks.read(paths.text_of(plan)) if plan else []
    for other, _ in others:
        clash = waves.clash(found, task, tasks.number(other))
        if clash and clash.why == "depends":
            return ("cannot start %s beside %s — one of the two tasks depends on the other, so they build one after "
                    "the other (D82). Wait for %s's line, join it (council patch apply %d), then queue %s"
                    % (slug, other, other, tasks.number(other), slug))
        if clash:
            return ("cannot start %s beside %s — their Touches overlap: %s, so their builders would change the same "
                    "files (D82). Wait for %s's line, join it (council patch apply %d), then queue %s"
                    % (slug, other, "; ".join(clash.entries), other, tasks.number(other), slug))
    if not copies.of(run, slug):
        return ("cannot start %s beside %s — %s has no copy of its own yet, and builders work together only each in "
                "its own copy (D82): council copy make %s, then queue it again"
                % (slug, ", ".join(other for other, _ in others), slug, slug))
    return None


def done(run: Path) -> set:
    """The tasks a later task may build on: each build seat recorded done with no NEEDS: note, no copy left on record
    and its last round, when it was built in a copy, joined onto the code root (a join drops the copy; a copy dropped
    by hand leaves its round unjoined)."""
    joined = {(join.task, join.round) for join in patches.joins(run)}
    last = {one.task: one for one in patches.rounds(run)}
    return {number for number, row in ((tasks.number(row.get("slug", "")), row) for row in seats.rows(run)
                                       if SEAT.fullmatch(row.get("slug", "")))
            if row.get("state") == "done" and not needs(row.get("note", "")) and not copies.of(run, "task-%d" % number)
            and (number not in last or not last[number].copy or (number, last[number].round) in joined)}


def wave(run: Path, found: list[tasks.Task]) -> tuple[list[int], list[int], int]:
    """The next wave (records.waves.together over the plan's tasks): its tasks, those of them already queued or
    running, and `- builders at once:`."""
    started = [tasks.number(row.get("slug", "")) for row in seats.rows(run)
               if row.get("state") in STARTED and SEAT.fullmatch(row.get("slug", ""))]
    limit = waves.builders_at_once(Path(run).parent.parent)
    return waves.together(found, done(run), started, limit), started, limit


def dispatch_refusal(run: Path, slug: str) -> str | None:
    """Why a council-builder for build seat <slug> can't go out: start_refusal, or its seat isn't on record queued.
    The rules above read the seat records, so a builder sent before its seat is queued would be held to an empty
    record; and the dispatch that goes out takes the seat (council seat's taken: queued to running), so a seat
    already running has its builder. None when it may go, or when <slug> is no build seat."""
    why = start_refusal(run, slug)
    state = seat_rows.cell(run, slug, "state")
    if why or task_of(run, slug) is None or state == "queued":
        return why
    if state == "running":
        agent = seat_rows.cell(run, slug, "agent")
        return ("cannot start a builder for %s — a builder went out for it already (its seat is running since %s, %s),"
                " and one builder at a time edits project code (D42). Wait for its line and record it (council seat %s"
                " done tokens=<n> tools=<n>). If that dispatch started no agent, record it: council seat %s failed "
                "note=\"dispatch failed\", then council seat %s queued, and dispatch again"
                % (slug, seat_rows.cell(run, slug, "updated") or "?",
                   "agent " + agent if agent else "no agent on record yet", slug, slug, slug))
    return ("cannot start a builder for %s — its seat isn't queued, so the helper can't hold it to one builder at a "
            "time (D42). Queue it first: council seat %s queued, then dispatch again" % (slug, slug))


def _fix_refusal(run: Path, slug: str, task: int) -> str | None:
    """A NEEDS: fix stop that stands on task <task> or on a task it depends on, all the way down: read from the
    seat's note whatever its row's state, so recording the stopped seat failed or skipped does not lift it."""
    under = depends_on(run, task)
    for row in seats.rows(run):
        number, where_ = tasks.number(row.get("slug", "")), fix_at(row.get("note", ""))
        if number not in under or where_ is None:
            continue
        if stop_of(run, row.get("slug", "")) != STANDS:
            continue
        how = "this is that task" if number == task else "task %d depends on it" % task
        return ("cannot start %s — task %d stopped with NEEDS: fix at %s (seat %s), and %s: the code under it is "
                "wrong. Tell the user what is wrong and what is stopped, record their decision in their words with "
                "council state decision=\"…\", and build the fix as its own task above the stopped one"
                % (slug, number, where_, row.get("slug", ""), how))
    return None


def note_refusal(run: Path, slug: str, note: str) -> str | None:
    """Why build seat <slug> can't take a new note=: its note is a NEEDS: fix stop that stands, and a new note would
    lift the stop with no decision on record. None when it may, or when <slug> is no build seat."""
    held = seat_rows.cell(run, slug, "note")
    if not note or note == held or task_of(run, slug) is None or fix_at(held) is None \
            or stop_of(run, slug) != STANDS:
        return None
    return ("seat %s's note is its NEEDS: fix stop, which stands — a new note= would lift it with no decision on "
            "record. Record the seat without note= (council seat %s <state>); the stop ends once the user's "
            "decision is on record (council state decision=\"…\") or the task's after-%d gate passes, and the note "
            "once the seat has run again and is recorded done" % (slug, slug, task_of(run, slug)))


def depends_on(run: Path, task: int) -> set:
    """Task <task> and every task it depends on, through the input= plan's Depends on rows at every level; the task
    alone when the run names no plan, the plan can't be read or doesn't hold the task."""
    _, plan = task_slice.plan_of(run)
    found = {one.number: tasks.depends(one.rows.get("depends on")) for one in
             (tasks.read(paths.text_of(plan)) if plan else [])}
    seen, todo = {task}, list(found.get(task, []))
    while todo:
        number = todo.pop()
        if number not in seen:
            seen.add(number)
            todo += found.get(number, [])
    return seen


def verdicts(run: Path) -> dict[str, str]:
    """Each saved gate's last verdict: pass (exit 0) or fail."""
    return {gate["name"]: "pass" if gate["exit"] == 0 else "fail" for gate in gates.results(run)}


def resolved(run: Path, slug: str, task: int, proofs: dict) -> bool:
    """Seat <slug>'s stop on task <task> is resolved once the task's own after-<n> gate passed after the stop: a
    gate.finished `passed` event for after-<n> later in the stream (by seq) than the stop's own done. With no stream,
    or no stop in it, the gate's last verdict (proofs, as verdicts reads them) answers: what can't be read never
    refuses."""
    rows, at = _stop(run, slug)
    return _resolved(rows, at, task, proofs)


def resolved_tasks(run: Path, proofs: dict) -> set:
    """The tasks whose seats' NEEDS: stops are all resolved (council tree's `was stopped:`)."""
    found: dict = {}
    for row in seats.rows(run):
        slug, number = row.get("slug", ""), tasks.number(row.get("slug", ""))
        if number is not None and needs(row.get("note", "")):
            found[number] = found.get(number, True) and resolved(run, slug, number, proofs)
    return {number for number, done in found.items() if done}


def _resolved(rows: list[list[str]], at: int, task: int, proofs: dict) -> bool:
    gate = "after-%d" % task
    if at < 0:
        return proofs.get(gate) == "pass"
    stop = cells.leading(rows[at][1])
    return any(row[3] == "gate.finished" and row[4] == gate and row[5] == "passed" and cells.leading(row[1]) > stop
               for row in rows)


def stop_of(run: Path, slug: str) -> str:
    """The one reader of a stop: '' when seat <slug>'s row carries no NEEDS: note; else RESOLVED when the task its
    slug names (task-3, T3) has its after-<n> gate passed after the stop (resolved); RELEASED when a decision of the
    user's, the whole run's or that task's own, is on record from the stop's minute on (rounds.decisions_since, >=:
    a decision in that same minute counts); else STANDS. The stop's moment is the seat's first finish in the event
    stream after its last start (_stop); a run with no stream, or no such finish, has no moment, and it reads RELEASED
    unless the after gate's last verdict is a pass: what the helper can't read never refuses."""
    if not needs(seat_rows.cell(run, slug, "note")):
        return ""
    rows, at = _stop(run, slug)
    number = tasks.number(slug)
    if number is not None and _resolved(rows, at, number, verdicts(run) if at < 0 else {}):
        return RESOLVED
    from council.commands import rounds      # datetime, only once a stop is read (D34)
    when = rows[at][2] if at >= 0 else ""
    if not when or rounds.decisions_since(run, rounds.local_minute(when), number) > 0:
        return RELEASED
    return STANDS


def _stop(run: Path, slug: str) -> tuple[list[list[str]], int]:
    """The event stream's rows (each padded to seven cells) and the index of the seat's first finish after its last
    start (queued or running): done, or failed, blocked or skipped when the stop was recorded so; -1 when there is
    no stream or no such finish."""
    if not events.path(run).is_file():
        return [], -1
    rows = [row + [""] * 7 for row in events.table(run).rows]
    at = -1
    for n, row in enumerate(rows):
        if row[3] != "seat.updated" or row[4] != slug:
            continue
        if row[5] in STARTED:
            at = -1
        elif row[5] in FINISHED and at < 0:
            at = n
    return rows, at


def missing_report(run: Path, slug: str, note: str) -> str:
    """The report a done build seat still lacks (report-<n>.md, empty or not there); '' when it is there, when the
    builder stopped with a NEEDS: line (it writes no round) — given now, or kept on a seat already done with it, so a
    late usage report on the stop needs no report — or when <slug> is no build seat."""
    task = task_of(run, slug)
    kept = seat_rows.cell(run, slug, "note") if seat_rows.cell(run, slug, "state") == "done" else ""
    if task is None or needs(note or kept):
        return ""
    file = report_head.report(run, task)
    return "" if file.is_file() and file.stat().st_size > 0 else file.as_posix()


def starts(run: Path, slug: str, state: str) -> bool:
    """The call starts a build seat: queued, or running when it was neither queued nor running."""
    return state in STARTED and task_of(run, slug) is not None \
        and seat_rows.cell(run, slug, "state") not in STARTED


def unsaved(run: Path, task: int | None = None) -> tuple[patches.Round | None, str, list[str]]:
    """What the next round is diffed from (the run's last saved round in the code root or joined onto it, None before
    the first, and its tree; else the commit the run opened on) and the files on disk that differ from it, .council/
    left out: [] when none do, or when either side can't be read; in the code root, the files a merge made after the
    last round brought in are left out too (merged.of_run). For a task whose seat has its own copy (D82), the copy's
    files against its last round there, else the commit it was made at."""
    from council.commands import patch       # patch save's own start
    held = copies.of(run, "task-%d" % task) if task is not None else None
    if held:
        start = copies.start(run, held)
        last = next((one for one in reversed(patches.rounds(run, task)) if one.tree == start), None)
        top = held.path
    else:
        last, start = patch.since(run, patches.rounds(run))
        top = resolve.field(run, "code-root") or where.this_tree()
    now = git.files_tree(top) if start else ""
    if not now or now == start:
        return last, start, []
    code, data = git.run(top, "diff", "--name-only", "--no-renames", "--no-ext-diff", start, now, *git.between(),
                         names=True)
    if code != 0:
        return last, start, []
    files = [name for name in data.decode("utf-8", "surrogateescape").split("\n") if name]
    if not held:                              # what a merge brought in after the last round is no one's edit
        from council.commands import merged
        files = [name for name in files if name not in set(merged.of_run(run, top, last, now, files))]
    return last, start, files


def outside_round(run: Path, slug: str) -> list[str]:
    """The files unsaved names, each on its line under one that says since when: an edit outside a round, or a file
    a gate left. Nothing when there is no difference, or when either side can't be read."""
    held = copies.of(run, slug)
    last, start, files = unsaved(run, task_of(run, slug))
    if not files:
        return []
    since = ("the last saved round (task %d round %d)" % (last.task, last.round) if last else
             "its copy was made (%s)" % held.commit[:12] if held else
             "the commit the run opened on (%s)" % start[:12])
    return ["council: %d file(s) changed since %s, outside any round — an edit made outside a round, or a file a "
            "gate left. council patch save puts them in task %d's round:" % (len(files), since, task_of(run, slug))] \
        + ["council:   " + name for name in files]


def say_outside(run: Path, slug: str) -> None:
    """The notice of outside_round, on stderr as the seat's other notices are; never a refusal."""
    try:
        lines = outside_round(run, slug)
    except (OSError, ValueError):
        lines = []
    for line in lines:
        cli.warn(line)

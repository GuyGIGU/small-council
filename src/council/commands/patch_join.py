"""council patch apply <task> for a round saved in a build seat's own copy (D82): the round joined onto the code root.

The round is merged three ways in an index of the council's own (the copy's base, the code root's files now, the
round), then the difference written to the files, all or nothing; a clash changes nothing and names the next step:
the task built again on the joined project. Before the merge, the files the round wrote are judged, not only its
task's Touches: a file outside them that another task of the same wave (a copy made from the same files) also wrote
or names in its Touches is a clash too, and every such file is recorded in the run as a `copy.leaked` event (the
report names it). A join is recorded (patches/T<n>-<r>-joined.json) with the code root's tree it stands for: the round
merged onto the last saved or joined round's tree (stands_for), so an edit made in the code root outside any round is
never taken into it, and the next seat still names it as changed outside a round. The copy is dropped."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Callable

from council import clock, git
from council.commands import cli, event_note, task_slice
from council.records import copies, patches, paths, seat_rows, tasks, waves

EMPTY = "0" * 40


def join(run: Path, one: patches.Round, top: str, patch: Path) -> int:
    """The round put on the code root, recorded as joined, and its copy dropped; a refusal, nothing changed."""
    from council.commands import patch_apply      # the one git apply, and its reading of git's errors
    seat, task = "task-%d" % one.task, one.task
    if seat_rows.cell(run, seat, "state") in ("queued", "running"):
        raise cli.Refusal("patch apply refused, nothing changed: %s is still %s in its copy — wait for its line and "
                          "record it (council seat %s done …), then join its round" % (
                              seat, seat_rows.cell(run, seat, "state"), seat))
    leaked, clashes = leaks(run, one)
    now = git.files_tree(top)
    merged, clashed = merge(top, now, patch) if now else ("", ["the code root's files (git could not read them)"])
    if clashes or clashed or not merged or merged == now:
        if leaked:
            _leaked(run, one, leaked, clashes, "refused")
        why = "they already hold it" if merged == now and not clashed and not clashes else "they clash with it: " \
            + ", ".join(clashed or clashes or ["git could not write the merged files"])
        raise cli.Refusal("patch apply refused, nothing changed: task %d round %d, built in %s's copy, can't be joined "
                          "onto the files in %s — %s. Build the task again on the joined project: council copy drop "
                          "%s, then council seat %s queued, and its builder works in the code root (say the clash on "
                          "its Start: line)" % (task, one.round, seat, top, why, seat, seat))
    wrong = written(top, now, merged, patch_apply.redo)
    if wrong:
        raise cli.Refusal("patch apply refused, nothing changed: the joined files don't go on the files in %s cleanly: "
                          "%s — council patch show %d lists its rounds" % (top, ", ".join(wrong), task))
    patches.write_join(run, patches.Join(task, one.round, patches.next_seq(run), clock.now_utc(),
                                         stands_for(run, top, one, merged, patch)))
    if leaked:
        _leaked(run, one, leaked, [], "joined")
    held = copies.of(run, seat)
    dropped = ""
    if held and held.tree == one.base:
        from council.commands import builder_copy    # its copy goes with the join
        dropped = builder_copy.discard(run, held)
    cli.say("patch: task %d round %d joined onto the files in %s from %s's copy · %d file(s): %s — recorded as joined; "
            "%s%s" % (task, one.round, top, seat, len(one.files), ", ".join(one.files) or "none",
                      dropped or ("its copy dropped" if held else "no copy was left to drop"),
                      "; it wrote outside its Touches: %s (recorded)" % ", ".join(leaked) if leaked else ""))
    return 0


def leaks(run: Path, one: patches.Round) -> tuple[list[str], list[str]]:
    """The files the round wrote outside its task's Touches, and of those the ones another task of its wave wrote
    too, or names in its Touches (a lockfile or a migration overlaps every task), each said with that task."""
    _, plan = task_slice.plan_of(run)
    found = {task.number: task for task in (tasks.read(paths.text_of(plan)) if plan else [])}
    mine = waves.entries(found[one.task].rows.get("touches")) if one.task in found else [waves.EVERYTHING]
    leaked = [name for name in one.files if not waves.covers(mine, name.lower())]
    if not leaked:
        return [], []
    wrote: dict[int, set] = {}
    for other in patches.rounds(run):
        if other.task != one.task and other.copy and other.base == one.base:
            wrote.setdefault(other.task, set()).update(name.lower() for name in other.files)
    for held in copies.rows(run):
        number = tasks.number(held.seat)
        if number is not None and number != one.task and held.tree == one.base and seat_rows.cell(
                run, held.seat, "state") in ("queued", "running", "done"):
            wrote.setdefault(number, set())
    clashes = []
    for name in leaked:
        for number in sorted(wrote):
            claims = waves.entries(found[number].rows.get("touches")) if number in found else [waves.EVERYTHING]
            if name.lower() in wrote[number] or waves.covers(claims, name.lower()) or waves.shared(name):
                clashes.append("%s (task %d %s)" % (name, number, "wrote it too" if name.lower() in wrote[number]
                                                     else "names it in its Touches" if waves.covers(
                                                         claims, name.lower()) else "may change it too: a lockfile "
                                                     "or a migration"))
                break
    return leaked, clashes


def _leaked(run: Path, one: patches.Round, leaked: list[str], clashes: list[str], value: str) -> None:
    """The one line the report names: a `copy.leaked` event, its files and the tasks they clashed with."""
    files = " ".join(name.replace(";", ",") for name in leaked[:10]) + (" …" if len(leaked) > 10 else "")
    event_note.append(run, "copy.leaked", "task-%d" % one.task, value, "round=%d;files=%s;clashed=%d"
                      % (one.round, files, len(clashes)), "the files task %d wrote outside its Touches were not "
                      "recorded" % one.task)


def merge(top: str, now: str, patch: Path) -> tuple[str, list[str]]:
    """The tree <now> with the round's patch merged in three ways, in an index of the council's own: the merged tree,
    or the files that clash (git's words when it names none)."""
    from council.commands import patch_apply
    handle, index = tempfile.mkstemp(prefix="council-join-", suffix=".index")
    os.close(handle)
    os.remove(index)
    given = {"GIT_INDEX_FILE": index, "LC_ALL": "C", "LANGUAGE": "C"}
    try:
        if git.text(top, "read-tree", now, extra=given) is None:
            return "", ["the code root's files (git read-tree failed)"]
        try:
            git.output(top, "apply", "--3way", "--cached", "--whitespace=nowarn", str(patch), extra=given)
        except git.GitError as failure:
            named = [line.strip()[2:] for line in str(failure).splitlines() if line.strip().startswith("U ")]
            return "", named or patch_apply.files_named(str(failure))
        return git.text(top, "write-tree", extra=given) or "", []
    finally:
        _gone(index)


def stands_for(run: Path, top: str, one: patches.Round, merged: str, patch: Path) -> str:
    """The code root's tree the join stands for: the round merged onto the tree the next round there is diffed from
    (patch.since: the last round saved or joined, else the commit the run opened on), so what else differs on disk
    stays outside any round. A round already in that tree (joined again after patch revert took it off) is that tree
    with the round's files — those it changed, added or removed — as the join left them (merged). merged itself when
    that tree can't be read or made."""
    from council.commands import patch as saving
    last, opened = saving.since(run, patches.rounds(run))
    base = opened if last else git.text(top, "rev-parse", "-q", "--verify", opened + "^{tree}") if opened else None
    if base:
        onto, clashed = merge(top, base, patch)
        if onto and not clashed and onto != base:
            return onto
    code, data = git.run(top, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", one.base, one.tree,
                         *git.between(), names=True)
    names = [name for name in data.split(b"\0") if name] if code == 0 else []
    if not base or not names:
        return merged
    entries = {}
    for at in range(0, len(names), 200):          # a long round in parts: a command line has a length limit
        code, listed = git.run(top, "ls-tree", "-r", "-z", "--full-tree", merged, *(
            name.decode("utf-8", "surrogateescape") for name in names[at:at + 200]), names=True)
        if code != 0:
            return merged
        for line in listed.split(b"\0"):
            if b"\t" in line:
                head, name = line.split(b"\t", 1)
                mode, _, sha = head.split(b" ")
                entries[name] = mode + b" " + sha
    info = b"".join(entries.get(name, b"0 " + EMPTY.encode("ascii")) + b"\t" + name + b"\0" for name in names)
    return _tree(top, base, info) or merged


def _tree(top: str, base: str, info: bytes) -> str:
    """base with the index entries in info (update-index -z --index-info's) put in, in an index of its own; ''."""
    handle, index = tempfile.mkstemp(prefix="council-join-", suffix=".index")
    os.close(handle)
    os.remove(index)
    given = {"GIT_INDEX_FILE": index}
    try:
        if git.text(top, "read-tree", base, extra=given) is None:
            return ""
        if git.run(top, "update-index", "-z", "--index-info", given=info, extra=given)[0] != 0:
            return ""
        return git.text(top, "write-tree", extra=given) or ""
    finally:
        _gone(index)


def written(top: str, now: str, merged: str, redo: Callable[[str, Path], list[str]]) -> list[str]:
    """The difference between the files now and the merged tree put on the files through redo: [] when it went."""
    from council.commands import patch_apply
    try:
        data = git.output(top, "-c", "core.quotePath=false", "diff", "--binary", "--no-color", "--no-ext-diff",
                          "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", now, merged, *git.between())
    except git.GitError as failure:
        return patch_apply.files_named(str(failure))
    handle, name = tempfile.mkstemp(prefix="council-join-", suffix=".patch")
    with os.fdopen(handle, "wb") as out:
        out.write(data)
    try:
        return redo(top, Path(name))
    finally:
        os.remove(name)


def _gone(index: str) -> None:
    for left in (index, index + ".lock"):
        if os.path.exists(left):
            os.remove(left)

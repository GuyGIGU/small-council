"""council patch save <task> [<report>] [--base <rev>] · council patch show <task>: a build round's report and its
diff, checked against each other before the verifier sees either (references/run/builder-report.md). council patch
apply|revert <task> [--round <r>] puts a saved round on or takes it off the code root; council patch hold <task> takes
the edits no round holds off it into patches/T<n>-held.patch, and patch apply <task> --held puts them back
(patch_apply).

save reads the round's report head (`<run>/report-<n>.md` unless another file is named), takes the round's diff
(from the run's last saved round, else the commit the run opened on, to the files on disk now; what a merge made
after that round brought in is left out, merged.py) and refuses the round — saving nothing — when the head can't be
read, a fix gives no cause or one that hasn't earned a code change, a test, assertion or rule (a line of CLAUDE.md,
AGENTS.md or the book) went with no word in Removed, or it is a third fix round in the same files with no redesign.
Otherwise it saves the patch, its record and the task's history, and names the files
outside the task's slice and the lines that look like a workaround, as questions for the verifier. A second save by
the builder now at work (rounds.same_dispatch) replaces the round it saved: same number, diffed from where it was.
A task whose seat has its own copy (D82, council copy make) saves its round from the copy, diffed from the commit the
copy was made at; every check above still applies."""
from __future__ import annotations

from pathlib import Path

from council import clock, diff, git
from council.commands import cli, gate_output, patch_checks, patch_history, resolve, task_slice
from council.records import home as where
from council.records import copies, patches, report_head, tasks

USAGE = ("usage: council patch save <task> [<report>] [--base <rev>] | patch show <task> | patch apply|revert <task> "
         "[--round <r>] | patch hold <task> | patch apply <task> --held [--run <folder>]")
WORDS = {"save": 3, "show": 2, "apply": 2, "revert": 2, "hold": 2}     # each verb's most words, its own included


def main(args: cli.Args, words: list[str]) -> int:
    cli.takes_flags(args, "patch", "base", "round", "held")
    if len(words) < 2 or words[0] not in WORDS or len(words) > WORDS[words[0]]:
        raise cli.Refusal(USAGE)
    task = tasks.number(words[1])
    if task is None:
        raise cli.Refusal("patch %s takes a task number (3 or T3), not '%s'" % (words[0], words[1]))
    if args.value("round") and words[0] in ("save", "show", "hold"):
        raise cli.Refusal("patch %s doesn't take --round — patch apply|revert <task> --round <r> does" % words[0])
    if args.value("held") and words[0] != "apply":
        raise cli.Refusal("patch %s doesn't take --held — patch apply <task> --held puts a task's held edits back"
                          % words[0])
    run = resolve.run_folder(args)
    if words[0] in ("apply", "revert", "hold"):
        from council.commands import patch_apply
        return patch_apply.main(args, run, words[0], task)
    if words[0] == "show":
        cli.say_all(patch_history.lines(run, task) or ["patch: task %d has no saved rounds — council patch save %d "
                                                       "once its report is written" % (task, task)])
        return 0
    report = Path(where.native(words[2])) if len(words) == 3 else report_head.report(run, task)
    return save(run, task, report, args.value("base"))


def _building(run: Path) -> None:
    mode, status = resolve.field(run, "mode"), resolve.field(run, "status")
    if mode != "council-implement":
        raise cli.Refusal("patch save is for a build's rounds (council-implement); this run is %s"
                          % (mode or "of no mode"))
    if status in ("complete", "abandoned"):
        raise cli.Refusal("this run is %s: a round is saved while the build is open — open a new run for more work"
                          % status)


def save(run: Path, task: int, report: Path, base: str) -> int:
    _building(run)
    head, wrong = report_head.read(report)
    if head is None:
        _refuse(task, ["the head of %s can't be read: %s" % (report.as_posix(), problem) for problem in wrong])
    held = copies.of(run, "task-%d" % task)
    top = held.path if held else resolve.field(run, "code-root") or where.this_tree()
    every, earlier = patches.rounds(run), patches.rounds(run, task)
    again = _again(run, task, every, earlier, held)
    if again:
        every, earlier = [one for one in every if one != again], earlier[:-1]
    start = base or held.tree if held else start_of(run, top, base, every)
    tree = git.files_tree(top)
    if not tree:
        raise cli.Refusal("can't read the files in %s as a git tree — patch save needs the code root in git" % top)
    start, apart = (start, []) if held or base else _merged_out(run, top, every, start, tree)
    data = round_diff(top, start, tree, "council patch save %d --base <rev>" % task)
    found = diff.files(data.decode("utf-8", "surrogateescape"))
    files = [file.path for file in found]
    problems = _problems(run, task, head, counted(run, earlier, held), found, files)
    if problems:
        _refuse(task, problems)
    out, cut = _slice(run, task, files)
    one = patches.Round(task, len(earlier) + 1, again.seq if again else patches.next_seq(run),
                        clock.now_utc(), start, tree, files,
                        sum(len(f.added) for f in found), sum(len(f.removed) for f in found), head._asdict(),
                        out, [list(sign) for sign in patch_checks.signs(found)], cut, held.seat if held else "")
    try:
        saved = patches.write(run, one, data)
        story = patches.write_history(run, task, patch_history.lines(run, task))
    except OSError as failure:
        raise cli.Refusal("can't write the round into %s (%s) — make the run folder writable, then save again"
                          % (patches.folder(run).as_posix(), failure)) from None
    if again:
        cli.say("patch: round %d replaces the round %d this builder saved before (%s) — its seat has not been recorded "
                "done since, so this is no fix round" % (one.round, again.round, again.at))
    patch_history.said(one, saved, story)
    if apart:
        cli.say("patch: %d file(s) a merge brought in after the last round are left out of this round: %s"
                % (len(apart), ", ".join(apart[:8]) + (" …" if len(apart) > 8 else "")))
    return 0


def _merged_out(run: Path, top: str, every: list[patches.Round], start: str, tree: str) -> tuple[str, list[str]]:
    """The round's start with what a merge brought in after the last round already on it (merged.based), and those
    files; (start, []) when no merge brought any."""
    from council.commands import merged       # git log, only for a round in the code root
    code, data = git.run(top, "diff", "--name-only", "--no-renames", start, tree, *git.between(), names=True)
    files = [name for name in data.decode("utf-8", "surrogateescape").split("\n") if name] if code == 0 else []
    apart = merged.of_run(run, top, since(run, every)[0], tree, files)
    return merged.based(top, start, tree, apart), apart


def _again(run: Path, task: int, every: list[patches.Round], earlier: list[patches.Round],
           held: copies.Copy | None) -> patches.Round | None:
    """The round this save replaces: the task's last, when it was saved by the builder now at work
    (rounds.same_dispatch) and nothing was saved on its files since — the run's last round in the code root, or in a
    copy the copy's own last; None when this save is a new round."""
    if not earlier:
        return None
    if held and (earlier[-1].copy != held.seat or earlier[-1].base != held.tree):
        return None
    if not held and every[-1] != earlier[-1]:
        return None
    from council.commands import rounds    # datetime, only once a task has a round (D34)
    return earlier[-1] if rounds.same_dispatch(run, task, earlier[-1].at) else None


def counted(run: Path, earlier: list[patches.Round], held: copies.Copy | None) -> list[patches.Round]:
    """The task's earlier rounds that make this one a fix: every round in the code root, a round from a copy that was
    joined onto it, and the rounds in this same copy. A round from a copy that was never joined (its join clashed, so
    the task is built again on the joined project) built nothing there."""
    joined = {(join.task, join.round) for join in patches.joins(run)}
    return [one for one in earlier if not one.copy or (one.task, one.round) in joined
            or (held is not None and one.copy == held.seat and one.base == held.tree)]


def round_diff(top: str, start: str, tree: str, base_step: str) -> bytes:
    """The diff from start to tree as a round saves it: binary, renames found, file names as they are (git's path
    quoting off, so a name like tést.py is recorded as written); refused, naming the base step, when git can't."""
    try:
        return git.output(top, "-c", "core.quotePath=false", "diff", "--binary", "--no-color", "--no-ext-diff",
                          "--no-textconv", "-M", "--src-prefix=a/", "--dst-prefix=b/", start, tree, *git.between())
    except git.GitError as failure:
        raise cli.Refusal("git can't diff %s against the files now (%s) — name a base: %s"
                          % (start[:12], failure, base_step)) from None


def _refuse(task: int, problems: list[str]) -> None:
    for problem in problems:
        cli.warn("patch: " + problem)
    raise cli.Refusal("patch save refused, nothing saved: %d problem(s) above — fix the report or the change, then "
                      "council patch save %d" % (len(problems), task))


def since(run: Path, every: list[patches.Round]) -> tuple[patches.Round | None, str]:
    """What a round in the code root is diffed from with no --base: the run's last saved round there and its tree, or
    the last round joined from a seat's copy (council patch apply) and the code root's tree after the join, whichever
    came last; else no round and the commit the run opened on (start-head; '' when it records none). A round saved in
    a copy, not yet joined, is no change to the code root. council context build names it in a pack."""
    points = [(one.seq, one, one.tree) for one in every if not one.copy]
    for join in patches.joins(run):
        kept = next((one for one in every if (one.task, one.round) == (join.task, join.round)), None)
        if kept:
            points.append((join.seq, kept, join.tree))
    if points:
        _, last, tree = max(points, key=lambda point: point[0])
        return last, tree
    return None, resolve.field(run, "start-head")


def start_of(run: Path, top: str, base: str, every: list[patches.Round]) -> str:
    """The tree the round starts from: --base; else the run's last saved round; else the commit it opened on."""
    if base:
        return base
    last, opened = since(run, every)
    if last:
        return opened
    found = git.text(top, "rev-parse", "-q", "--verify", opened + "^{tree}") if opened else None
    if not found:
        raise cli.Refusal("this run has no commit it opened on (start-head), so the first round has no start — "
                          "name one: council patch save <task> --base <rev>")
    return found


def _problems(run: Path, task: int, head: report_head.Head, earlier: list[patches.Round],
              found: list[diff.File], files: list[str]) -> list[str]:
    """Why the round can't be saved, in order: its cause, what it removed unsaid, a third fix round."""
    out = []
    if earlier and not head.fix():
        out.append("round %d of task %d is a fix: name its cause — Cause: <what was wrong> · state: REPRODUCED "
                   "(or OBSERVED)" % (len(earlier) + 1, task))
    elif head.fix() and head.state not in report_head.EARNED and files:
        out.append("the cause is %s: it hasn't earned a code change. Measure it first — a probe whose output "
                   "settles it (references/run/repair-loop.md, Unknowns) — then write state: REPRODUCED or "
                   "OBSERVED; or take the change out and return NEEDS: <question>" % head.state)
    root = resolve.field(run, "code-root") or where.this_tree()
    rules = patch_checks.book_paths(where.run_home(run), where.native(root)) if root not in ("", "-") else frozenset()
    missing = patch_checks.unlisted(patch_checks.removals(found, rules), head.removed, head.removed_none())
    for item in missing[:10]:
        out.append("%s removed, and the head's Removed line doesn't name it: %s:%d %s" % (
            item.kind, item.path, item.line, item.name or gate_output.clip(item.text, 70)))
    if missing:
        out.append("name each in Removed: (its file, a test by its name) with where it stands now, or put it back"
                   + (" — %d more not shown" % (len(missing) - 10) if len(missing) > 10 else ""))
    if len(earlier) >= 3:
        from council.commands import rounds    # datetime, only when a third fix round is possible (D34)
        refused = rounds.third_fix_round(run, task, [(r.files, r.head.get("redesign", ""), r.at) for r in earlier],
                                         files, head.redesign)
        out += [refused] if refused else []
    return out


def _slice(run: Path, task: int, files: list[str]) -> tuple[list[str], str]:
    """The changed files outside the task's slice (task_slice), and where the slice came from or why it was
    skipped."""
    found = task_slice.of(run, task)
    if not found.named:
        return [], "skipped — the run records no input= plan (council state input=<plan>)"
    if found.task is None:
        return [], "skipped — %s has no task %d" % (found.named, task)
    if not found.paths:
        return [], "skipped — task %d's Owner and Touches name no path" % task
    return patch_checks.outside(files, found.paths), "%s, task %d: %s" % (found.named, task, ", ".join(found.paths))

"""council copy make task-<n> | copy drop task-<n> | copy [--run <folder>]: a build seat's own copy of the project
(D82), so up to `- builders at once:` builders work together without touching the same files.

copy make snapshots the code root's files as they are now — committed, staged, unstaged and untracked; what
.gitignore ignores and the council home left out — by git commit-tree, as council restore point does, keeps the commit
by refs/council/copy/<run>/task-<n>, and checks it out as a git worktree outside the project, under the system's
temporary folder (records.copies.folder): nothing in the owner's branch, index or files moves. Then the ignored files
the checks still need are copied in (the code root's .worktreeinclude, one glob per line; else .env and .env.* at its
top), and the config's `- copy setup: <command>` runs there once (its output in <run>/gates/<seat>/copy-setup.txt; a
failure refuses the copy). A task whose Depends on is not done and joined gets no copy. The seat's builder works there
(its orders name it), its rounds are saved from there, and the Chair joins its round onto the code root with council
patch apply, which drops the copy. copy drop removes a copy and its ref by hand, refused while it holds edits no saved
round has; a NEEDS: stop recorded on the seat holds its edits and drops it (stopped); a run's close removes every copy
left, once none holds work a close would lose (loose). copy alone lists them."""
from __future__ import annotations

import contextlib
import shutil
from pathlib import Path
from typing import NamedTuple

from council import clock, git
from council.commands import cli, closed, event_note, resolve, restore, task_slice
from council.records import config, copies, patches, seat_rows, tasks, waves

INCLUDE, DEFAULT_INCLUDE = ".worktreeinclude", (".env", ".env.*")
SETUP_LIMIT = 1800         # a copy's setup command with no `- gate time limit:`: 30 minutes

USAGE = "usage: council copy make task-<n> | copy drop task-<n> | copy [--run <folder>] — a build seat's own copy"


def main(args: cli.Args, words: list[str]) -> int:
    cli.takes_flags(args, "copy")
    if not words:
        return show(resolve.run_folder(args))
    if len(words) != 2 or words[0] not in ("make", "drop"):
        raise cli.Refusal(USAGE)
    number = tasks.number(words[1])
    if number is None:
        raise cli.Refusal("copy %s takes a build seat, task-<n> (task-3, T3 or 3), not '%s'" % (words[0], words[1]))
    run = resolve.run_folder(args)
    closed.refuse(run, "its copies went with its close; open a new run for more work")
    if resolve.field(run, "mode") != "council-implement":
        raise cli.Refusal("copy is for a build's seats (council-implement); this run is %s"
                          % (resolve.field(run, "mode") or "of no mode"))
    seat = "task-%d" % number
    if words[0] == "drop":
        return drop(run, seat)
    return make(run, seat, number)


def show(run: Path) -> int:
    found = copies.rows(run)
    if not found:
        cli.say("copy: no copies on record for %s — its builders work in the code root" % run.name)
    for one in found:
        cli.say("copy: %s · %s · made %s at %s" % (one.seat, one.path, one.made, one.commit[:12]))
    return 0


def make(run: Path, seat: str, number: int) -> int:
    named, content = task_slice.plan(run, "copy make " + seat)
    if all(task.number != number for task in tasks.read(content)):
        raise cli.Refusal("%s has no task %d — a copy is for one of its tasks: council copy make task-<n>"
                          % (named, number))
    if waves.builders_at_once(Path(run).parent.parent) == 1:
        raise cli.Refusal("the config's `- builders at once: 1` builds one task at a time in the code root, which "
                          "needs no copy — queue the seat as it is: council seat %s queued" % seat)
    state = seat_rows.cell(run, seat, "state")
    if state in ("queued", "running"):
        raise cli.Refusal("%s is %s already, in the code root — a copy is made before its seat is queued. Wait for "
                          "its line and record it (council seat %s done …)" % (seat, state, seat))
    _waiting(run, seat, number, content)
    top = restore.in_git(run)
    if not top:
        raise cli.Refusal("the code root is not a git repository, so no copy can be made — build its tasks one at a "
                          "time: put `- builders at once: 1` in the config")
    lock = copies.file(run).with_name(copies.FILE + ".lock")
    with event_note.locked(lock, "no copy was made: the copies' lock is unavailable (%s)" % lock.as_posix()):
        if copies.of(run, seat):
            raise cli.Refusal("%s has its copy already (%s) — council copy lists the copies" % (
                seat, copies.of(run, seat).path))
        one = _checkout(run, seat, top)
        brought = _include(top, Path(one.path))
        failed = _setup(run, one)
        if failed:
            _remove(top, run, one)
            raise cli.Refusal(failed)
        try:
            copies.add(run, one)
        except OSError as failure:
            _remove(top, run, one)
            raise cli.Refusal("can't record the copy in %s (%s) — make the run folder writable, then run this again"
                              % (copies.file(run).as_posix(), failure)) from None
    cli.say("copy: %s's own copy of the project → %s, made at %s (the code root's files as they are now, kept as "
            "%s); nothing in the project moved. Its builder works there: its orders name it (council context build "
            "%s). %s" % (seat, one.path, one.commit[:12], copies.ref(run, seat), seat, _said(brought, run, one)))
    return 0


def _waiting(run: Path, seat: str, number: int, content: str) -> None:
    """Refuse a copy made before the work it rests on is on the code root: a copy is the files as they are, so every
    task its Depends on names must be done and, when built in a copy, joined (build_seat.done)."""
    from council.commands import build_seat      # the one reading of what is done and joined
    why = build_seat.depends_refusal(run, seat, number)
    if why:
        raise cli.Refusal("no copy made: " + why.replace("then queue %s" % seat, "then make its copy"))
    mine = next((one for one in tasks.read(content) if one.number == number), None)
    held = {one.number for one in tasks.read(content)}
    waiting = [other for other in (tasks.depends(mine.rows.get("depends on")) if mine else [])
               if other in held and other not in build_seat.done(run)]
    if waiting:
        raise cli.Refusal("no copy made: %s depends on task %s, which is not done yet — a copy is the files as they "
                          "are, so it would not hold that work. Build %s first; council tree names what may start now"
                          % (seat, ", ".join(str(other) for other in waiting), "it" if len(waiting) == 1 else "them"))


def _said(brought: list[str], run: Path, one: copies.Copy) -> str:
    """What the copy holds beyond the project's tracked files: the ignored files brought in, and the setup's run."""
    words = ("Ignored files brought in: %s" % (", ".join(brought[:5]) + (" …" if len(brought) > 5 else ""))
             if brought else "No ignored file was brought in (.worktreeinclude names them, one glob per line)")
    if copies.setup(Path(run).parent.parent):
        return words + "; its setup ran (%s)" % copies.setup_output(run, one.seat).as_posix()
    return words + ("; files git ignores (installed packages, built output) are not in it, so its first check may "
                    "need a full build (`- copy setup: <command>` in the config runs one in each copy)")


def _include(top: str, where_: Path) -> list[str]:
    """The ignored files the checks still need, copied into the copy where it has no file of that name: those the
    code root's .worktreeinclude names, one glob per line (blank lines and # notes skipped), else .env and .env.* at
    its top. A glob that leaves the code root, and anything under .git or the council home, is skipped."""
    try:
        listed = (Path(top) / INCLUDE).read_text(encoding="utf-8", errors="replace").splitlines()
        globs = [line.strip().lstrip("/") for line in listed if line.strip() and not line.strip().startswith("#")]
    except OSError:
        globs = list(DEFAULT_INCLUDE)
    brought: list[str] = []
    for pattern in globs:
        try:
            found = sorted(Path(top).glob(pattern)) if ".." not in pattern.split("/") else []
        except (ValueError, NotImplementedError, OSError):
            continue
        for match in found:
            for each in [match] if match.is_file() else sorted(match.rglob("*")) if match.is_dir() else []:
                name = each.relative_to(top).as_posix()
                target = where_ / name
                if each.is_symlink() or not each.is_file() or name.split("/")[0] in (".git", ".council") \
                        or target.exists() or name in brought:
                    continue
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(str(each), str(target))
                    brought.append(name)
                except OSError:
                    continue
    return brought


def _setup(run: Path, one: copies.Copy) -> str:
    """The config's `- copy setup: <command>`, run once in the new copy under the gate time limit (else 30 minutes),
    its output kept in the run: '' when it passed or there is none, else the refusal naming its output."""
    home = Path(run).parent.parent
    command = copies.setup(home)
    if not command:
        return ""
    from council.commands import gate_exec         # the one way a command of the project's runs
    out = copies.setup_output(run, one.seat)
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as failure:
        return "can't write %s (%s) — make the run folder writable, then run this again" % (out.as_posix(), failure)
    seconds, _ = config.gate_time_limit(home)
    code, timed_out = gate_exec.execute(one.path, "", command, out.as_posix(), seconds or SETUP_LIMIT)
    if code == 0:
        return ""
    return ("no copy made: the config's copy setup (`%s`) %s in %s's copy — its output is in %s. Fix the command or "
            "what it needs, then run council copy make %s again" % (
                command, "timed out" if timed_out else "failed (exit %d)" % code, one.seat, out.as_posix(), one.seat))


def _checkout(run: Path, seat: str, top: str) -> copies.Copy:
    """The snapshot's commit, its ref and the worktree; a refusal, with nothing left behind, when git can't."""
    where = copies.folder(run, seat)
    if where.exists():
        raise cli.Refusal("%s is there already, though no copy is on record for %s — move it aside, then run this "
                          "again" % (where.as_posix(), seat))
    head = git.text(top, "rev-parse", "-q", "--verify", "HEAD^{commit}") or ""
    tree = git.files_tree(top)
    commit = tree and git.text(top, "commit-tree", tree, *(["-p", head] if head else []), "-m",
                               "Small Council copy — run %s, %s" % (run.name, seat), extra=restore.NAMED)
    if not commit or git.text(top, "update-ref", copies.ref(run, seat), commit) is None:
        raise cli.Refusal("git could not record the code root's files for a copy (git add, commit-tree or update-ref "
                          "failed) — check `git status` runs cleanly there, then run this again")
    one = copies.Copy(seat, where.as_posix(), commit, tree, clock.now_sec())
    where.parent.mkdir(parents=True, exist_ok=True)
    code, _ = git.run(top, "worktree", "add", "--detach", "--quiet", str(where), commit)
    if code != 0:
        _remove(top, run, one)
        raise cli.Refusal("git could not check the copy out into %s (git worktree add exit %d) — check `git worktree "
                          "list` runs cleanly in %s, then run this again" % (where.as_posix(), code, top))
    return one


def drop(run: Path, seat: str) -> int:
    one = copies.of(run, seat)
    if one is None:
        raise cli.Refusal("%s has no copy on record — council copy lists the copies" % seat)
    loose = unsaved(run, one)
    if loose:
        number = tasks.number(seat)
        raise cli.Refusal("%s's copy holds edits no saved round has (%d file(s): %s) — save them (council patch save "
                          "%d) or keep them aside (council patch hold %d), then drop it again"
                          % (seat, len(loose), ", ".join(loose[:5]) + (" …" if len(loose) > 5 else ""), number, number))
    said = discard(run, one)
    cli.say("copy: dropped %s's copy (%s) and its ref%s" % (seat, one.path, "; " + said if said else ""))
    return 0


def unsaved(run: Path, one: copies.Copy) -> list[str]:
    """The files in a copy that differ from its last saved round there (else from the commit it was made at); [] when
    none do, or when either side can't be read."""
    start = copies.start(run, one)
    now = git.files_tree(one.path) if Path(one.path).is_dir() else ""
    if not now or now == start:
        return []
    code, data = git.run(one.path, "diff", "--name-only", "--no-renames", "--no-ext-diff", start, now, *git.between(),
                         names=True)
    return [name for name in data.decode("utf-8", "surrogateescape").split("\n") if name] if code == 0 else []


def discard(run: Path, one: copies.Copy) -> str:
    """Remove a copy, its ref and its row: what could not be removed, said as the next step; '' when all went."""
    top = restore.in_git(run)
    left = _remove(top, run, one) if top else [one.path]
    try:
        copies.remove(run, one.seat)
    except OSError:
        left.append(copies.file(run).as_posix())
    return ("could not remove %s — remove it by hand (git worktree remove --force <folder>; git worktree prune)"
            % ", ".join(left)) if left else ""


def _remove(top: str, run: Path, one: copies.Copy) -> list[str]:
    """The worktree (and the run's folder of copies, once empty), then the ref: what is left of them."""
    left = []
    if Path(one.path).exists() and git.run(top, "worktree", "remove", "--force", one.path)[0] != 0:
        shutil.rmtree(one.path, ignore_errors=True)
    git.run(top, "worktree", "prune")
    if Path(one.path).exists():
        left.append(one.path)
    else:
        with contextlib.suppress(OSError):
            Path(one.path).parent.rmdir()          # the run's folder of copies, when this was its last
    if git.run(top, "update-ref", "-d", copies.ref(run, one.seat))[0] != 0:
        left.append(copies.ref(run, one.seat))
    return left


class Loose(NamedTuple):
    """What removing a copy would lose: its edits no saved round has, and its saved rounds not joined."""

    one: copies.Copy
    files: list
    rounds: list


def loose(run: Path) -> list[Loose]:
    """Every copy on record that holds work a close would lose."""
    joined = {(join.task, join.round) for join in patches.joins(run)}
    found = []
    for one in copies.rows(run):
        kept = [saved.round for saved in patches.rounds(run, tasks.number(one.seat)) if saved.copy == one.seat
                and saved.base == one.tree and (saved.task, saved.round) not in joined]
        files = unsaved(run, one)
        if files or kept:
            found.append(Loose(one, files, kept))
    return found


def stopped(run: Path, seat: str) -> None:
    """A NEEDS: stop recorded on a seat that works in its own copy: its edits no round has are held (council patch
    hold), and the copy dropped, so the task resumes on the files as they are once the decision or the fix is joined —
    in a fresh copy or alone in the code root — never in a copy made before it. Said on stderr; never a refusal."""
    one = copies.of(run, seat)
    number = tasks.number(seat)
    if one is None or number is None:
        return
    if unsaved(run, one):
        from council.commands import patch_apply
        try:
            patch_apply.hold(run, number)
        except cli.Refusal as refused:
            cli.warn("council: %s stopped in its own copy, which holds edits no round has, and they could not be held "
                     "(%s) — the copy stays: hold them (council patch hold %d), then council copy drop %s"
                     % (seat, refused, number, seat))
            return
    said = discard(run, one)
    cli.warn("council: %s stopped in its own copy, so the copy is dropped%s — once the decision or the fix is joined, "
             "it resumes on the joined files: council copy make %s (a fresh copy), or queue it alone in the code root%s"
             % (seat, "; " + said if said else "", seat, "; its held edits go back on with council patch apply %d "
                "--held" % number if patches.held(run, number).is_file() else ""))

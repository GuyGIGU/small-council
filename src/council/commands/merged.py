"""What a merge brought onto a build's code root after its last round (a merge of main into the branch): no builder's
edit, so never a change outside a round (build_seat.unsaved) and never part of the next round's diff (patch save).

A file counts as brought in when a merge commit on HEAD's own line (its first parents), made since the commit the run
opened on and after the last round was saved, changed it, and the file on disk now is exactly what that merge left
(the same blob, or gone when the merge deleted it). A file the merge touched and a builder edited after is a change
like any other. Whatever git can't tell, nothing is set apart."""
from __future__ import annotations

from pathlib import Path

from council import clock, git
from council.records import patches

ZERO = "0" * 40


def brought(top: str, since: str, after: str = "") -> dict[str, str]:
    """Each path the merges since `since` (a commit) brought in, as the blob the last of them left there ('' when it
    deleted the path); only merges committed after `after` (a round's UTC stamp, '' for any). {} when git can't say."""
    if not since:
        return {}
    listed = git.text(top, "log", "--merges", "--first-parent", "--reverse", "--format=%H %ct", since + "..HEAD")
    moment = clock.utc_moment(after) if after else None
    found: dict[str, str] = {}
    for line in (listed or "").splitlines():
        commit, _, when = line.partition(" ")
        if moment is not None and (not when.isdigit() or int(when) <= moment.timestamp()):
            continue
        code, data = git.run(top, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", commit + "^1", commit,
                             names=True)
        if code != 0:
            return {}
        parts = data.decode("utf-8", "surrogateescape").split("\0")
        for head, path in zip(parts[0::2], parts[1::2]):
            fields = head.split()
            if len(fields) >= 5 and path:
                found[path] = "" if fields[4].startswith("D") else fields[3]
    return found


def blobs(top: str, tree: str, paths: list[str]) -> dict[str, tuple[str, str]]:
    """Each path's (mode, blob) in tree; a path the tree doesn't hold is left out."""
    if not paths:
        return {}
    code, data = git.run(top, "ls-tree", "-r", "-z", tree, "--", *paths, names=True)
    out: dict[str, tuple[str, str]] = {}
    for entry in data.decode("utf-8", "surrogateescape").split("\0") if code == 0 else []:
        meta, _, path = entry.partition("\t")
        fields = meta.split()
        if len(fields) == 3 and path:
            out[path] = (fields[0], fields[2])
    return out


def apart(top: str, now: str, files: list[str], merged: dict[str, str]) -> list[str]:
    """The files among `files` (changed since a round) whose content now is just what a merge brought in."""
    named = [path for path in files if path in merged]
    held = blobs(top, now, named)
    return [path for path in named if (held[path][1] if path in held else "") == merged[path]]


def of_run(run: Path, top: str, last: patches.Round | None, now: str, files: list[str]) -> list[str]:
    """The files among `files` (changed in the code root since the run's last round, else since it opened) that a
    merge made after that round brought in, as apart() finds them; [] when none or git can't tell."""
    from council.commands import resolve
    since = resolve.field(run, "start-head")
    merged = brought(top, since, last.at if last else "") if since and files else {}
    return apart(top, now, files, merged) if merged else []


def based(top: str, start: str, now: str, paths: list[str]) -> str:
    """start (a tree) with the merged-in paths as they are in now, so a round diffed from it leaves them out; start
    itself when there are none or git can't build the tree."""
    if not paths:
        return start
    import os
    import tempfile
    held = blobs(top, now, paths)
    lines = "".join("%s %s\t%s\n" % (held[path][0], held[path][1], path) if path in held else
                    "0 %s\t%s\n" % (ZERO, path) for path in paths)
    handle, index = tempfile.mkstemp(prefix="council-merged-", suffix=".index")
    os.close(handle)
    os.remove(index)
    given = {"GIT_INDEX_FILE": index}
    try:
        if git.run(top, "read-tree", start, extra=given)[0] != 0 or \
                git.run(top, "update-index", "--index-info", given=lines.encode("utf-8", "surrogateescape"),
                        extra=given)[0] != 0:
            return start
        return git.text(top, "write-tree", extra=given) or start
    finally:
        for left in (index, index + ".lock"):
            if os.path.exists(left):
                os.remove(left)

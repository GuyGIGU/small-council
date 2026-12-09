"""A build's copies (D82): `<run>/copies.tsv`, one row for each build seat that works in its own copy of the project,
made by `council copy make` — the seat, the copy's folder (a git worktree outside the project, under the system's
temporary folder: `<tmp>/council-copies/<run id>/task-<n>`, so the project's own tools never scan it and its paths
stay short), the commit it was made at (kept by `refs/council/copy/<run>/task-<n>`), that commit's tree (what a round
in the copy is diffed from) and when. `council copy drop`, a join by `council patch apply` and a run's close remove
the row. Copies made from the same files (one wave's) share their tree, so `wave` names a copy's neighbours."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import NamedTuple

from council.records import cells, config, patches, paths, tasks

FILE = "copies.tsv"
HEAD = "seat\tpath\tcommit\ttree\tmade\n"
FOLDER = "council-copies"
REF = "refs/council/copy/"
SETUP, GATES = "copy setup", "copy gates"        # the config's lines: a command run in each new copy; together or not


class Copy(NamedTuple):
    """One seat's copy, as copies.tsv holds it."""

    seat: str
    path: str
    commit: str
    tree: str
    made: str


def file(run: str | Path) -> Path:
    return Path(run) / FILE


def folder(run: str | Path, seat: str) -> Path:
    """Where seat's copy goes: <tmp>/council-copies/<run id>/<seat>, the run id a short hash of the run folder's path,
    so two projects' runs of the same minute never share a folder."""
    named = hashlib.sha256(os.path.abspath(str(run)).encode("utf-8", "surrogateescape")).hexdigest()[:10]
    return root() / named / seat


def root() -> Path:
    """The folder every copy goes under, <tmp>/council-copies: the permission rules council-init offers name it. The
    temporary folder by its real path (a long name, not an 8.3 one like GUYCO~1; links followed), the one Claude Code
    matches a rule against."""
    import tempfile      # only a copy's folder needs it (D34)
    return Path(os.path.realpath(tempfile.gettempdir())) / FOLDER


def setup(home: str | Path | None) -> str:
    """`- copy setup: <command>` (backticks round it dropped): run once in each new copy; '' with no line."""
    found = config.pref(home, SETUP)
    return found.said.strip().strip("`").strip() if found else ""


def setup_output(run: str | Path, seat: str) -> Path:
    """Where a copy's setup run keeps its output: <run>/gates/<seat>/copy-setup.txt."""
    return Path(run) / "gates" / seat / "copy-setup.txt"


def gates_together(home: str | Path | None) -> bool:
    """`- copy gates: together`: gates in two copies may run at once, one lock per copy. Without it (or with `one at a
    time`) a gate in a copy waits for the run's one lock, so two test suites never share ports, databases or caches;
    any other value is said once on stderr and read as one at a time."""
    found = config.pref(home, GATES)
    if found and found.value not in ("together", "one at a time"):
        config.unread(found, "one at a time")
    return bool(found) and found.value == "together"


def ref(run: str | Path, seat: str) -> str:
    """The ref that keeps the commit seat's copy was made at."""
    return REF + Path(run).name + "/" + seat


def rows(run: str | Path) -> list[Copy]:
    """Every copy on record, in the order made; a row with a cell missing is left out."""
    found = []
    for row in cells.tsv_rows(paths.run_text(Path(run), FILE)):
        one = Copy(*(row.get(key, "") for key in Copy._fields))
        if all(one):
            found.append(one)
    return found


def of(run: str | Path, seat: str) -> Copy | None:
    """seat's copy, when one is on record; None for a seat that works in the code root."""
    return next((one for one in rows(run) if one.seat == seat), None)


def add(run: str | Path, one: Copy) -> None:
    """Record a copy (OSError when the file can't be written)."""
    paths.append_row(file(run), HEAD, tuple(one))


def remove(run: str | Path, seat: str) -> None:
    """Take seat's row out, the others kept as they are (OSError when the file can't be written)."""
    kept = [one for one in rows(run) if one.seat != seat]
    data = HEAD + "".join("\t".join(one) + "\n" for one in kept)
    paths.atomic_write(file(run), data.encode("utf-8", "surrogateescape"), FILE + ".", keep_mode=True)


def wave(run: str | Path, one: Copy) -> list[Copy]:
    """The other copies on record made from the same files as one (its wave's neighbours)."""
    return [other for other in rows(run) if other.seat != one.seat and other.tree == one.tree]


def start(run: str | Path, one: Copy) -> str:
    """What the next round in a seat's copy is diffed from: its last round saved there, else the commit's tree."""
    saved = [kept for kept in patches.rounds(run, tasks.number(one.seat)) if kept.copy == one.seat
             and kept.base == one.tree]
    return saved[-1].tree if saved else one.tree

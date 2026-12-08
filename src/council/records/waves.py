"""Which build tasks may run together (D82): the one rule, read by the build seat, council tree and the status's pace.

A task is ready once every task its Depends on names is done. Two tasks may run together only when neither depends
on the other, directly or through a chain, and their Touches cells share no file: the same file overlaps; a folder
entry overlaps every file under it; an entry that is no path ('one scenario', 'about 29 test files') overlaps
everything, and so do a task with no Touches row and an empty Touches cell; a lockfile (package-lock.json, poetry.lock
…) and anything under a migrations folder overlap every other task (any task that adds a package or a table changes
them). A wave is the tasks that go out together, at most `- builders at once:` of them, taken in plan order."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable, NamedTuple

from council.records import config, tasks

EVERYTHING = "*"           # an entry that is no path: it overlaps every other task
NOTHING = ("-", "—", "none", "nothing", "n/a")      # an empty cell is no answer: it overlaps everything
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "bun.lock",
             "poetry.lock", "pipfile.lock", "uv.lock", "pdm.lock", "cargo.lock", "go.sum", "gemfile.lock",
             "composer.lock", "mix.lock", "pubspec.lock", "podfile.lock", "package.resolved", "flake.lock")
MIGRATIONS = ("migrations", "migrate")
BUILDERS, MOST = "builders at once", 3   # the config line, and the most build seats at once (also its default)


def builders_at_once(home: str | Path | None) -> int:
    """`- builders at once: <1..3>` (config.pref), how many build seats may work together, each in its own copy;
    else 3 (also, said once on stderr, for any other value). 1 is one builder at a time in the code root, as before."""
    found = config.pref(home, BUILDERS)
    if found and not re.fullmatch(r"[1-3]", found.value):
        config.unread(found, str(MOST))
    return int(found.value) if found and re.fullmatch(r"[1-3]", found.value) else MOST


class Clash(NamedTuple):
    """Why two tasks may not run together: 'depends' (one rests on the other) or 'overlap', with the entries met."""

    why: str
    entries: list


def entries(cell: str | None) -> list[str]:
    """A Touches cell's entries, each a path lower-cased with no leading './' (a folder keeps no trailing '/'), or
    EVERYTHING for an entry that is no path; none for a task that touches nothing ('—', 'none'). A missing or empty
    cell is [EVERYTHING]: what can't be read never runs beside another task. A cell splits at commas and semicolons, a
    span in backticks staying whole; a note in brackets after a path, '(new)', is dropped."""
    if cell is None:
        return [EVERYTHING]
    if cell.strip().strip("`").strip().lower() in NOTHING:
        return []
    found = []
    for part in _parts(cell):
        bare = re.sub(r"\([^)]*\)", " ", part).strip()
        quoted = bare.startswith("`") and bare.endswith("`") and len(bare) > 1     # a span in backticks: spaces kept
        word = bare.strip("`'\"").strip()
        word = word[2:-2].strip() if len(word) > 4 and word.startswith("**") and word.endswith("**") else word
        word = word.rstrip(".").strip()
        if not word:
            continue
        word = word[2:] if word.startswith("./") else word
        found.append(_path(word, quoted))
    return list(dict.fromkeys(found)) or [EVERYTHING]


def _parts(cell: str) -> list[str]:
    """The cell split at commas and semicolons outside backticks."""
    parts, current, inside = [], "", False
    for char in cell:
        if char == "`":
            inside = not inside
        if char in ",;" and not inside:
            parts.append(current)
            current = ""
        else:
            current += char
    return parts + [current]


def _path(word: str, quoted: bool = False) -> str:
    """One entry as a path, or EVERYTHING when it is no path: a path holds no space (unless it was in backticks) and
    is a file with an extension or holds a '/'. A wildcard keeps only the folder before it ('src/*.py' is src)."""
    word = re.sub(r":[0-9]+(?:-[0-9]+)?$", "", word)
    if " " in word and not quoted or not word or not ("/" in word or re.fullmatch(r"[\w .@+~-]*\.[A-Za-z0-9]+", word)):
        return EVERYTHING
    if re.search(r"[*?\[]", word):
        word = word[:re.search(r"[*?\[]", word).start()].rsplit("/", 1)[0] if "/" in word else ""
        if not word:
            return EVERYTHING
    return word.rstrip("/").lower()


def shared(path: str) -> bool:
    """A path every task may change: a lockfile, or one in (or a folder that is) a migrations folder."""
    parts = path.lower().split("/")
    return parts[-1] in LOCKFILES or any(part in MIGRATIONS for part in parts)


def covers(found: list[str], path: str) -> bool:
    """Whether a task's Touches entries name this path (lower-cased): the same file, a folder above it, or an entry
    that is no path. Here a lockfile or a migration is covered only as any other path is: a join that finds one
    written outside a round's Touches judges it shared (every task's) itself."""
    return any(entry in (EVERYTHING, path) or path.startswith(entry + "/") for entry in found)


def met(one: list[str], other: list[str]) -> list[str]:
    """The entries of two tasks' Touches that overlap, each pair said once ('a.py', 'game/tests ~ game/tests/x.py')."""
    found = []
    for a in one:
        for b in other:
            if EVERYTHING in (a, b):
                said = "an entry that is no path, so everything"
            elif shared(a) or shared(b):
                said = "%s, which every task may change (a lockfile or a migration)" % (a if shared(a) else b)
            elif a == b:
                said = a
            elif b.startswith(a + "/") or a.startswith(b + "/"):
                said = "%s ~ %s" % (a, b)
            else:
                continue
            if said not in found:
                found.append(said)
    return found


def under(found: list[tasks.Task], number: int) -> set:
    """Every task <number> depends on, at every level (itself left out unless a chain comes back to it)."""
    depends = {task.number: tasks.depends(task.rows.get("depends on")) for task in found}
    seen, todo = set(), list(depends.get(number, []))
    while todo:
        one = todo.pop()
        if one not in seen:
            seen.add(one)
            todo += depends.get(one, [])
    return seen


def clash(found: list[tasks.Task], one: int, other: int) -> Clash | None:
    """Why tasks <one> and <other> may not run together, or None when they may. A task the plan doesn't hold is
    read as touching everything."""
    if other in under(found, one) or one in under(found, other):
        return Clash("depends", [])
    cells = {task.number: task.rows.get("touches") for task in found}
    shared = met(entries(cells.get(one)), entries(cells.get(other)))
    return Clash("overlap", shared) if shared else None


def ready(found: list[tasks.Task], done: Iterable[int]) -> list[int]:
    """The tasks not done whose Depends on are all done, in plan order."""
    finished = set(done)
    return [task.number for task in found if task.number not in finished
            and all(number in finished for number in tasks.depends(task.rows.get("depends on")))]


def together(found: list[tasks.Task], done: Iterable[int], started: list[int], limit: int) -> list[int]:
    """The next wave: the tasks started already (queued or running), then each ready task in plan order that may run
    beside every one taken so far, up to limit."""
    wave = list(started)
    for number in ready(found, done):
        if len(wave) >= max(limit, 1):
            break
        if number not in wave and all(clash(found, number, taken) is None for taken in wave):
            wave.append(number)
    return wave or ready(found, done)[:1]


def left(found: list[tasks.Task], done: Iterable[int], limit: int) -> int:
    """How many waves are still to run: the waves together takes one after another until every task is done; a task
    no wave can reach (a Depends on that names no task, or a loop) counts as a wave of its own."""
    finished, count = set(done), 0
    todo = [task.number for task in found if task.number not in finished]
    while todo:
        wave = together(found, finished, [], limit)
        if not wave:
            return count + len(todo)
        finished.update(wave)
        todo = [number for number in todo if number not in finished]
        count += 1
    return count

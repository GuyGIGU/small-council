"""build-pace.tsv in the council home: the build tasks the project's builds measured (D81), one row each — date, run,
task, model, tokens, minutes — kept to the last KEEP rows per builder model, which a build's complete close pools
into the config's figures. Its one reader and its one writer."""
from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

from council.records import cells, paths

NAME = "build-pace.tsv"
HEADER = ("date", "run", "task", "model", "tokens", "minutes")
KEEP = 20                       # rows per model: one small build never outweighs the builds before it


class Row(NamedTuple):
    date: str
    run: str
    task: str
    model: str
    tokens: int | None
    minutes: float | None


def path(home: str | Path) -> Path:
    return Path(home) / NAME


def measured_on(note: str) -> str:
    """The builder model a measured note names (`2026-12-08 on opus, could reach 30`: 'opus'), lower-cased; '' when
    it names none (a figure the owner wrote, or one measured before the model was kept)."""
    found = re.search(r"(?:\A|[ \t])on[ \t]+([A-Za-z][A-Za-z0-9._-]*)", note)
    return found.group(1).lower() if found else ""


def _number(cell: str) -> float | None:
    return float(cell) if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", cell) else None


def rows(home: str | Path) -> list[Row]:
    """The rows on disk, in order; a row with no model, or with neither figure, is skipped."""
    found = []
    for cell in cells.tab_rows((paths.contents(path(home)) or b"").decode("utf-8", "replace"))[1:]:
        cell = [cells.clean(c) for c in cell] + [""] * 6
        took, spent = _number(cell[5]), _number(cell[4])
        if cell[3] and (took is not None or spent is not None):
            found.append(Row(cell[0], cell[1], cell[2], cell[3], int(spent) if spent is not None else None, took))
    return found


def _line(row: Row) -> str:
    said = (row.date, row.run, row.task, row.model, "" if row.tokens is None else str(row.tokens),
            "" if row.minutes is None else "%.1f" % row.minutes)
    return "\t".join(cells.clean(c) for c in said)


def add(home: str | Path, new: list[Row]) -> list[Row]:
    """The file with this run's rows in place of any it had (a close read again adds nothing twice), each model kept
    to its last KEEP rows; the rows kept. OSError when it can't be written."""
    runs = {row.run for row in new}
    kept = [row for row in rows(home) if row.run not in runs] + list(new)
    count: dict[str, int] = {}
    for row in reversed(kept):
        count[row.model] = count.get(row.model, 0) + 1
    over = {model: n - KEEP for model, n in count.items() if n > KEEP}
    out = []
    for row in kept:
        if over.get(row.model, 0) > 0:
            over[row.model] -= 1
            continue
        out.append(row)
    data = "\n".join(["\t".join(HEADER)] + [_line(row) for row in out]) + "\n"
    paths.atomic_write(path(home), data.encode("utf-8"), ".build-pace-", keep_mode=True)
    return out

"""build-pace.tsv in the council home: what the project's runs measured, one row each — date, run, task, model,
tokens, minutes, kind, chair — kept to the last KEEP rows per kind and model. A build task's row (kind builder, its task
`task-<n>`, D81) holds one builder's tokens and minutes, which a build's complete close pools into the config's
figures; a whole run's row (kind review, plan, research, health, postgame or implement, its task `run`, D84) holds its
agents' tokens, its minutes and the Chair's own tokens, which the next run of that kind is quoted from. A row written
before the kind was kept is a builder's. Its one reader and its one writer."""
from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

from council.records import cells, paths

NAME = "build-pace.tsv"
HEADER = ("date", "run", "task", "model", "tokens", "minutes", "kind", "chair")
KEEP = 20                       # rows per kind and model: one small run never outweighs the runs before it
BUILDER = "builder"             # a build task's row (D81)
RUN = "run"                     # a whole run's task cell (D84)


class Row(NamedTuple):
    date: str
    run: str
    task: str
    model: str
    tokens: int | None
    minutes: float | None
    kind: str = BUILDER
    chair: int | None = None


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
    """The rows on disk, in order; a row with no model, or with no figure, is skipped."""
    found = []
    for cell in cells.tab_rows((paths.contents(path(home)) or b"").decode("utf-8", "replace"))[1:]:
        cell = [cells.clean(c) for c in cell] + [""] * 8
        took, spent, chair = _number(cell[5]), _number(cell[4]), _number(cell[7])
        if cell[3] and (took is not None or spent is not None or chair is not None):
            found.append(Row(cell[0], cell[1], cell[2], cell[3], _whole(spent), took, cell[6].lower() or BUILDER,
                             _whole(chair)))
    return found


def _whole(value: float | None) -> int | None:
    return int(value) if value is not None else None


def pooled(found: list[Row], kind: str, model: str) -> list[Row]:
    """The rows of one kind measured on one model: the only ones a quote of that kind on that model reads."""
    return [row for row in found if row.kind == kind and row.model == model]


def _line(row: Row) -> str:
    said = (row.date, row.run, row.task, row.model, "" if row.tokens is None else str(row.tokens),
            "" if row.minutes is None else "%.1f" % row.minutes, row.kind, "" if row.chair is None else str(row.chair))
    return "\t".join(cells.clean(c) for c in said)


def add(home: str | Path, new: list[Row]) -> list[Row]:
    """The file with this run's rows of each kind given in place of any it had (a close read again adds nothing twice),
    each kind and model kept to its last KEEP rows; the rows kept. OSError when it can't be written."""
    runs = {(row.run, row.kind) for row in new}
    kept = [row for row in rows(home) if (row.run, row.kind) not in runs] + list(new)
    count: dict[tuple[str, str], int] = {}
    for row in kept:
        count[(row.kind, row.model)] = count.get((row.kind, row.model), 0) + 1
    over = {key: n - KEEP for key, n in count.items() if n > KEEP}
    out = []
    for row in kept:
        if over.get((row.kind, row.model), 0) > 0:
            over[(row.kind, row.model)] -= 1
            continue
        out.append(row)
    data = "\n".join(["\t".join(HEADER)] + [_line(row) for row in out]) + "\n"
    paths.atomic_write(path(home), data.encode("utf-8"), ".build-pace-", keep_mode=True)
    return out

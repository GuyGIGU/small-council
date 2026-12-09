"""What each kind of run costs in this project (D84, extending D81). A complete close of a review, a plan, a research
run, a health pass, a post-game or an ordinary build (not fix mode, Light or Small: _ordinary_build) adds one row of
its kind to the council home's build-pace.tsv (pace_file, the one writer): the agents' tokens (every seat's whole
figure; a run with any figure missing adds nothing), its minutes (from its open to its close, pauses left out) and
the Chair's own tokens (close_report.chair, a whole figure only), on the session's model
(chair_usage.session_model). `council run open` quotes the next run of that kind on that model from those rows, the
last 20: the agents' middle figure and what it could reach (the 80th percentile), and the Chair's share on its own
line and in the total, the middle of its measured share of the agents' tokens, else 30% of them. With no rows on that
model, the kind's default. A build's builders are quoted per task from builder= (D81); only its Chair's share comes
from here."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from council import clock
from council.commands import build_pace, chair_usage, cli, resolve
from council.commands.audit import spans
from council.commands.audit_checks import Run
from council.records import config, pace_file, usage
from council.records.models import INHERIT

DEFAULTS = {"review": 500000, "plan": 250000, "research": 400000, "health": 250000, "postgame": 350000}
BUILD = "implement"                       # a build's own row: its Chair's share; its builders have rows of their own
SHARE = 0.30                              # the Chair's share of the agents' tokens until one is measured
NAMES = {"review": ("review", "reviews"), "plan": ("plan", "plans"), "research": ("research run", "research runs"),
         "health": ("health pass", "health passes"), "postgame": ("post-game", "post-games"),
         BUILD: ("build", "builds")}


class Quote(NamedTuple):
    """A kind's figures on one model: the agents' middle and could-reach tokens (the default when runs is 0), the
    Chair's share of them (measured on `shared` runs, else SHARE) and the minutes (None when none is measured)."""

    kind: str
    model: str
    runs: int
    agents: int
    reach: int
    share: float
    shared: int
    minutes: int | None
    longest: int | None

    @property
    def chair(self) -> int:
        return _thousand(self.agents * self.share)


def kind_of(mode: str) -> str:
    """A mode's kind of run ('review' for council-review); '' for a mode that is not priced from the history."""
    kind = mode[len("council-"):] if mode.startswith("council-") else ""
    return kind if kind in NAMES else ""


def _thousand(value: float) -> int:
    return max(int(value + 500) // 1000 * 1000, 0)


def priced(found: list, kind: str, model: str) -> Quote:
    """The quote these rows (one kind, one model) give."""
    spent = [row.tokens for row in found if row.tokens]
    ratios = [row.chair / row.tokens for row in found if row.tokens and row.chair is not None]
    took = [row.minutes for row in found if row.minutes is not None]
    agents = _thousand(build_pace.median(spent)) if spent else DEFAULTS.get(kind, 0)
    reach = _thousand(build_pace.reach(spent)) if spent else agents
    middle, most = (None if value is None else max(int(value + 0.5), 1)
                    for value in (build_pace.median(took), build_pace.reach(took)))
    return Quote(kind, model, len(spent), agents, reach, build_pace.median(ratios) if ratios else SHARE, len(ratios),
                 middle, most)


def quote(home: str | Path, mode: str, session: str) -> Quote | None:
    """The next run of this mode's quote, on the model the session runs on; None for a mode not priced here."""
    kind = kind_of(mode)
    if not kind:
        return None
    model = chair_usage.session_model(session)
    return priced(pace_file.pooled(pace_file.rows(home), kind, model), kind, model)


def _on(model: str) -> str:
    return "the session's model" if model == INHERIT else model


def _share(q: Quote) -> str:
    return "%d%% of the agents'" % round(q.share * 100) + ("" if q.shared else ", until measured")


def _source(q: Quote, runs: int) -> str:
    one, many = NAMES[q.kind]
    if not runs:
        return "a default until this project's %s on %s are measured" % (many, _on(q.model))
    return "measured on %d %s on %s" % (runs, many if runs > 1 else one, _on(q.model))


def _agents(q: Quote) -> str:
    return usage.token_text(q.agents) + (" (could reach %s)" % usage.token_text(q.reach) if q.runs else "")


def plan_values(q: Quote | None) -> dict[str, str]:
    """The run plan's {{ESTIMATE}}, {{ESTIMATE_WHY}} and {{CHAIR_ROW}} for this quote (none for no quote): the total
    with the Chair's share in it, and that share's own row; a build's share commented, for the Chair to work out on
    the agents' figure it quotes."""
    if q is None:
        return {}
    if q.kind == BUILD:
        return {"CHAIR_ROW": "# budget	run	chair-tokens	<%d%% of the builders' and the pair's tokens>	"
                             "the Chair's own share, %s: uncomment it and add it to estimated-tokens"
                             % (round(q.share * 100), _source(q, q.shared))}
    why = "the agents %s, %s, plus the Chair's own share" % (_agents(q), _source(q, q.runs))
    return {"ESTIMATE": str(q.agents + q.chair), "ESTIMATE_WHY": why,
            "CHAIR_ROW": "budget	run	chair-tokens	%d	the Chair's own share, %s; agents are compared with "
                         "the rest" % (q.chair, _share(q))}


def said(q: Quote | None) -> str:
    """The line `council run open` says of the quote, which the Chair passes on in plain words; '' for none."""
    if q is None:
        return ""
    if q.kind == BUILD:
        return ("the Chair's own share of this build: %d%% of the builders' and the pair's tokens, %s — quote it on "
                "its own line and add it to estimated-tokens (the plan's chair-tokens row)"
                % (round(q.share * 100), _source(q, q.shared)))
    time = ", and about %d minutes (could reach %d)" % (q.minutes, q.longest) if q.minutes and q.runs else ""
    return ("the quote for this %s: about %s tokens — the agents about %s and the Chair's own work about %s (%s), "
            "on its own line%s; %s" % (NAMES[q.kind][0], usage.token_text(q.agents + q.chair), _agents(q),
                                       usage.token_text(q.chair), _share(q), time, _source(q, q.runs)))


def minutes(run: Path) -> float | None:
    """The run's minutes: each span it was open, its open or resume to its pause or close (to now while open)."""
    now = datetime.now(timezone.utc)
    opened = spans(Run(run))
    return sum(((end or now) - start).total_seconds() / 60 for start, end in opened) if opened else None


def _ordinary_build(run: Path) -> bool:
    """A build whose Chair's share prices the next one: not fix mode, and its plan has a size above solo, a builder
    (a task-<n> seat selected) and neither the reader nor the runner skipped. A Light build, Light taken to full (no
    builder) or a Small one (no reader) has the Chair doing an agent's work, which would swell the measured share."""
    from council.records import plan as run_plan
    rows = run_plan.keyed(run_plan.text(run))
    picked = {ident for (kind, ident, field), value in rows.items()
              if kind == "seat" and field == "disposition" and value == "selected"}
    skipped = any(rows.get(("seat", seat, "disposition")) == "skipped" for seat in ("reader", "runner"))
    sized = rows.get(("run", "run", "size"), "") not in ("", "solo")
    return not build_pace.fix_mode(run) and sized and not skipped and any(ident.startswith("task-") for ident in picked)


def measure(run: Path, home: str, chair: int | None) -> str:
    """A complete close's row: the run's agents' tokens, minutes and the Chair's tokens, added to the history; the
    line the close says of the next quote of its kind, '' when nothing was added (not a priced mode, a build that is
    not an ordinary one, a figure missing, no agent ran, or no config)."""
    kind = kind_of(resolve.field(run, "mode"))
    if not kind or not config.path(home).is_file() or (kind == BUILD and not _ordinary_build(run)):
        return ""
    tokens = usage.usage_totals(usage.seat_list(run))["tokens"]
    if tokens["basis"] != "complete" or not tokens["known"]:
        return ""
    model = chair_usage.session_model(resolve.field(run, "session"))
    row = pace_file.Row(clock.now_date(), run.name, pace_file.RUN, model, tokens["known"], minutes(run), kind, chair)
    try:
        q = priced(pace_file.pooled(pace_file.add(home, [row]), kind, model), kind, model)
    except OSError:
        cli.warn("council: this run's measured figures were not written: %s can't be written" % pace_file.path(home))
        return ""
    if kind == BUILD:                     # its rows give a build only the Chair's share: said when it was measured
        return "" if chair is None else ("council: the next build's quote adds the Chair's own work at %d%% of the "
                                         "builders' and the pair's tokens, %s" % (round(q.share * 100),
                                                                                  _source(q, q.shared)))
    time = ", and about %d minutes (could reach %d)" % (q.minutes, q.longest) if q.minutes else ""
    return ("council: the next %s's quote: about %s tokens for the agents (could reach %s), the Chair's own work at "
            "%s%s, %s" % (NAMES[q.kind][0], usage.token_text(q.agents), usage.token_text(q.reach), _share(q), time,
                          _source(q, q.runs)))

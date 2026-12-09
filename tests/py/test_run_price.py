"""Honest prices for every kind of run (D84): a complete close adds the run's agents' tokens, minutes and the Chair's
own tokens to the home's history, and the next run of that kind on that model is quoted from it — the agents' middle
figure and could-reach, the Chair's share in the total and on its own row (measured, else 30%), else the kind's
default."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

import support

from council.commands import chair_usage, run_price
from council.records import pace_file

SEATS = b"slug\tstate\tagent\ttokens\tupdated\tnote\tagents\treported\n"
EVENTS = b"schema\tseq\tat\ttype\tsubject\tvalue\tdetail\n"


def build_plan(size: str = "squad", reader: str = "selected", runner: str = "selected",
               task: str = "selected") -> bytes:
    """A build's run plan: its size, and the reader's, the runner's and task-1's dispositions."""
    rows = [("run", "run", "size", size)] + [("seat", seat, "disposition", value)
                                             for seat, value in (("reader", reader), ("runner", runner),
                                                                 ("task-1", task))]
    return ("kind\tid\tfield\tvalue\treason\n" + "".join("\t".join(cells) + "\tx\n" for cells in rows)).encode()


def row(tokens: int | None, chair: int | None, minutes: float | None = 10.0, kind: str = "review",
        model: str = "opus") -> pace_file.Row:
    return pace_file.Row("D", "r", "run", model, tokens, minutes, kind, chair)


class QuoteTest(support.Scratch):
    def test_with_no_history_each_kind_has_its_own_default_and_the_chair_thirty_percent(self) -> None:
        for mode, agents in (("council-review", 500000), ("council-plan", 250000), ("council-research", 400000),
                             ("council-health", 250000), ("council-postgame", 350000)):
            q = run_price.quote(self.tmp, mode, "")
            values = run_price.plan_values(q)
            self.assertEqual((q.agents, q.chair, q.runs), (agents, round(agents * 0.3), 0))
            self.assertEqual(values["ESTIMATE"], str(agents + round(agents * 0.3)))
            self.assertTrue(values["CHAIR_ROW"].startswith("budget\trun\tchair-tokens\t%d\t" % round(agents * 0.3)))
            self.assertIn("a default until this project's", run_price.said(q))
        self.assertIsNone(run_price.quote(self.tmp, "council-init", ""))
        self.assertEqual((run_price.plan_values(None), run_price.said(None)), ({}, ""))

    def test_measured_the_middle_figure_could_reach_and_the_chairs_measured_share(self) -> None:
        q = run_price.priced([row(200000, 40000), row(300000, 90000, 20.0), row(600000, None, 40.0),
                              row(400000, 100000, 30.0)], "review", "opus")
        self.assertEqual((q.agents, q.reach, q.runs, q.shared, q.minutes, q.longest), (350000, 600000, 4, 3, 25, 40))
        self.assertAlmostEqual(q.share, 0.25)                   # 20%, 30% and 25%: the middle one
        self.assertEqual(q.chair, 88000)
        self.assertEqual(run_price.plan_values(q)["ESTIMATE"], "438000")
        self.assertIn("about 438k tokens — the agents about 350k (could reach 600k) and the Chair's own work about 88k "
                      "(25% of the agents'), on its own line, and about 25 minutes (could reach 40); measured on 4 "
                      "reviews on opus", run_price.said(q))

    def test_only_its_kind_on_its_model_is_read(self) -> None:
        pace_file.add(self.tmp, [row(100000, 10000), row(900000, 1000, kind="plan"), row(800000, 1000, model="sonnet"),
                                 pace_file.Row("D", "b", "task-1", "opus", 700000, 5.0)])
        with mock.patch.object(chair_usage, "session_model", return_value="opus"):
            self.assertEqual(run_price.quote(self.tmp, "council-review", "s").agents, 100000)
            self.assertEqual(run_price.quote(self.tmp, "council-health", "s").agents, 250000)
        with mock.patch.object(chair_usage, "session_model", return_value="fable"):
            self.assertEqual(run_price.quote(self.tmp, "council-review", "s").runs, 0)

    def test_a_build_gets_only_the_chairs_share_commented_for_the_chair_to_fill(self) -> None:
        q = run_price.priced([row(1000000, 200000, kind="implement")], "implement", "opus")
        values = run_price.plan_values(q)
        self.assertEqual(list(values), ["CHAIR_ROW"])
        self.assertTrue(values["CHAIR_ROW"].startswith("# budget\trun\tchair-tokens\t<20% of the builders'"))
        self.assertIn("measured on 1 build on opus", run_price.said(q))
        self.assertIn("30% of the builders'", run_price.said(run_price.priced([], "implement", "opus")))


class MeasureTest(support.Scratch):
    def run_of(self, mode: str, seats: bytes, given: str = ".council/plans/p.md",
               at: str = "090000") -> tuple[Path, str]:
        run = self.run_folder("2026-12-08-%s-%s" % (at, mode))
        (run / "session-state.md").write_bytes(b"status: in-progress\nmode: %s\nphase: deliver\ninput: %s\n"
                                               % (mode.encode(), given.encode()))
        (run / "seats.tsv").write_bytes(SEATS + seats)
        (run / "events.tsv").write_bytes(EVENTS + b"1\t1\t2026-12-08T09:00:00Z\trun.opened\trun\tx\t\n"
                                         b"1\t2\t2026-12-08T09:10:00Z\trun.paused\trun\tpaused\t\n"
                                         b"1\t3\t2026-12-08T10:00:00Z\trun.resumed\trun\tx\t\n"
                                         b"1\t4\t2026-12-08T10:05:00Z\trun.closed\trun\tcomplete\t\n")
        home = self.tmp / ".council"
        (home / "council.config.md").write_bytes(b"# C\n")
        return run, str(home)

    def test_a_complete_review_adds_its_row_and_says_the_next_quote(self) -> None:
        run, home = self.run_of("council-review", b"reader\tdone\ta\t300000\tT\t\t1\t1\n"
                                                  b"runner\tdone\tb\t100000\tT\t\t1\t1\n")
        said = run_price.measure(run, home, 100000)
        self.assertEqual(pace_file.rows(home), [pace_file.Row(pace_file.rows(home)[0].date, run.name, "run", "inherit",
                                                              400000, 15.0, "review", 100000)])
        self.assertIn("the next review's quote: about 400k tokens for the agents (could reach 400k), the Chair's own "
                      "work at 25% of the agents', and about 15 minutes (could reach 15), measured on 1 review on the "
                      "session's model", said)

    def test_a_missing_figure_fix_mode_or_another_mode_adds_nothing(self) -> None:
        run, home = self.run_of("council-review", b"reader\tdone\ta\t300000\tT\t\t1\t1\nrunner\tdone\tb\t\tT\t\t1\t0\n")
        self.assertEqual(run_price.measure(run, home, 1000), "")
        fix, _ = self.run_of("council-implement", b"task-1\tdone\ta\t300000\tT\t\t1\t1\n",
                             given=".council/reviews/2026-12-08-r.md")
        self.assertEqual(run_price.measure(fix, home, 1000), "")
        init, _ = self.run_of("council-init", b"map-a\tdone\ta\t300000\tT\t\t1\t1\n")
        self.assertEqual(run_price.measure(init, home, 1000), "")
        self.assertFalse(pace_file.path(home).exists())

    def test_a_build_without_the_chairs_figure_adds_its_row_and_says_nothing(self) -> None:
        run, home = self.run_of("council-implement", b"task-1\tdone\ta\t300000\tT\t\t1\t1\n")
        (run / "run-plan.tsv").write_bytes(build_plan())
        self.assertEqual(run_price.measure(run, home, None), "")
        self.assertEqual([(r.kind, r.tokens, r.chair) for r in pace_file.rows(home)], [("implement", 300000, None)])

    def test_a_light_small_or_light_made_full_build_adds_no_row(self) -> None:
        # The Chair builds a Light run and reads the diff in a Small one: its figure there is an agent's work too, and
        # would swell the share an ordinary build is quoted.
        plans = {"light": build_plan(size="solo", reader="skipped", runner="skipped", task="skipped"),
                 "small": build_plan(reader="skipped"), "light made full": build_plan(task="skipped"), "no plan": b""}
        for n, (name, plan) in enumerate(plans.items()):
            with self.subTest(name):
                run, home = self.run_of("council-implement", b"runner\tdone\ta\t300000\tT\t\t1\t1\n",
                                        at="10000%d" % n)
                if plan:
                    (run / "run-plan.tsv").write_bytes(plan)
                self.assertEqual(run_price.measure(run, home, 400000), "")
                self.assertFalse(pace_file.path(home).exists())
        run, home = self.run_of("council-implement", b"task-1\tdone\ta\t300000\tT\t\t1\t1\n", at="110000")
        (run / "run-plan.tsv").write_bytes(build_plan())
        self.assertIn("the next build's quote adds the Chair's own work", run_price.measure(run, home, 60000))
        self.assertEqual([(r.kind, r.chair) for r in pace_file.rows(home)], [("implement", 60000)])


class SessionModelTest(support.Scratch):
    def test_the_latest_main_thread_calls_model_family(self) -> None:
        folder = self.tmp / "projects" / "p"
        folder.mkdir(parents=True)
        lines = [{"type": "assistant", "message": {"model": "claude-sonnet-4-6"}},
                 {"type": "assistant", "message": {"model": "claude-opus-5-5"}},
                 {"type": "assistant", "isSidechain": True, "message": {"model": "claude-haiku-4"}},
                 {"type": "assistant", "message": {"model": "<synthetic>"}}]
        (folder / "session-one.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.tmp)}):
            self.assertEqual(chair_usage.session_model("session-one"), "opus")
            self.assertEqual(chair_usage.session_model("session-none"), "inherit")
        self.assertEqual(chair_usage.session_model(""), "inherit")

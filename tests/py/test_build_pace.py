"""A build's measured pace (D81): its tasks' tokens and minutes at a complete close, pooled per builder model in the
home's build-pace.tsv, that model's median and could-reach figures written to the config's `- estimates:` builder= role
and `- tasks take:` line, and the status line's tasks done and time left."""
from __future__ import annotations

from pathlib import Path

import support

from council.commands import build_pace
from council.records import config, pace_file
from council.views import status_card, status_pace
from council.views.words import duration

SEATS = b"slug\tstate\tagent\ttokens\tupdated\tnote\tagents\treported\n"
EVENTS = b"schema\tseq\tat\ttype\tsubject\tvalue\tdetail\n"
CONFIG = b"# C\n\n## Run preferences\n- estimates: verifier=80k\n- checks take: 5 min\n"


class BuildPaceTest(support.Scratch):
    def build(self, seats: bytes = b"", moves: list[tuple[str, str, str]] = (), name: str = "090000",
              model: str = "", given: str = ".council/plans/p.md") -> Path:
        """A build run with these seats.tsv rows, these seat.updated events (slug, state, UTC minute), its task seats
        on this model in its plan (none: no model row) and this input."""
        run = self.run_folder("2026-12-08-%s-council-implement" % name)
        (run / "session-state.md").write_bytes(b"status: in-progress\nmode: council-implement\nphase: build\n"
                                               b"input: %s\n" % given.encode())
        (run / "seats.tsv").write_bytes(SEATS + seats)
        rows = "".join("1\t%d\t2026-12-08T%s:00Z\tseat.updated\t%s\t%s\t\n" % (n, at, slug, state)
                       for n, (slug, state, at) in enumerate(moves, 1))
        (run / "events.tsv").write_bytes(EVENTS + rows.encode())
        if model:
            (run / "run-plan.tsv").write_bytes(b"kind\tid\tfield\tvalue\treason\n" + b"".join(
                b"seat\ttask-%d\tmodel\t%s\tx\n" % (n, model.encode()) for n in range(1, 9)))
        return run

    def home(self, data: bytes = CONFIG) -> Path:
        home = self.tmp / ".council"
        home.mkdir(exist_ok=True)
        (home / "council.config.md").write_bytes(data)
        return home

    def test_tokens_are_each_build_seats_whole_figure(self) -> None:
        run = self.build(b"task-1\tdone\ta\t200000\tT\t\t1\t1\n"
                         b"task-2\tdone\tb\t400000\tT\t\t2\t2\n"       # two builders on one task: their sum
                         b"task-3\tdone\tc\t90000\tT\t\t2\t1\n"        # one run's usage missing: no whole figure
                         b"task-4\tdone\t\t\tT\t\t1\t0\n"              # no usage at all
                         b"reader\tdone\tr\t300000\tT\t\t1\t1\n")      # not a build seat
        self.assertEqual(build_pace.tokens(run), {"task-1": 200000, "task-2": 400000})

    def test_minutes_sum_each_builders_start_to_its_finish(self) -> None:
        run = self.build(moves=[("task-1", "queued", "09:00"), ("task-1", "running", "09:01"),
                                ("task-1", "running", "09:02"), ("task-1", "done", "09:21"),
                                ("task-2", "running", "09:30"), ("task-2", "done", "09:40"),
                                ("task-2", "queued", "09:45"), ("task-2", "running", "09:50"),
                                ("task-2", "done", "10:04"), ("task-3", "running", "10:10"),
                                ("reader", "running", "10:00"), ("reader", "done", "10:30")])
        self.assertEqual({slug: round(m) for slug, m in build_pace.minutes(run).items()},
                         {"task-1": 20, "task-2": 24})                  # task-3 never finished

    def test_no_event_stream_has_no_minutes(self) -> None:
        run = self.build()
        (run / "events.tsv").unlink()
        self.assertEqual(build_pace.minutes(run), {})

    def test_the_median_and_what_a_task_could_reach(self) -> None:
        self.assertEqual((build_pace.median([30, 10, 20]), build_pace.median([10, 40]), build_pace.median([])),
                         (20.0, 25.0, None))
        self.assertEqual([build_pace.reach(v) for v in ([5], [10, 40], list(range(1, 11)), [])],
                         [5.0, 40.0, 8.0, None])

    def test_a_tasks_model_is_its_plan_rows_else_inherit(self) -> None:
        self.assertEqual(build_pace.model_of(self.build(model="Opus"), "task-2"), "opus")
        self.assertEqual(build_pace.model_of(self.build(name="090001"), "task-2"), "inherit")

    def test_with_no_plan_row_a_tasks_model_is_the_configs_builder(self) -> None:
        home = self.home(CONFIG + b"- models: builder=opus, verifier=opus\n")
        self.assertEqual(build_pace.model_of(self.build(name="090002"), "task-2", home), "opus")
        self.assertEqual(build_pace.model_of(self.build(name="090003", model="sonnet"), "task-2", home), "sonnet")
        self.assertEqual(build_pace.model_of(self.build(name="090004"), "task-2", self.home()), "inherit")

    def test_builder_replaces_its_piece_and_keeps_the_other_roles_and_the_owners_notes(self) -> None:
        said = build_pace.with_builder(" verifier=80k, Builder = 450k, builder=9k (old)", "240k", "D on opus")
        self.assertEqual(said, "verifier=80k, builder=240k (builder measured D on opus) (old)")
        self.assertEqual(config.pref_of("- estimates: " + said).said, "verifier=80k, builder=240k")
        again = build_pace.with_builder(" builder=300k, verifier=80k (builder measured C on opus) # by hand", "240k",
                                        "D on opus")
        self.assertEqual(again, "builder=240k, verifier=80k (builder measured D on opus) # by hand")
        self.assertEqual(build_pace.with_builder(" verifier=80k<!-- mine -->", "240k", "D"),
                         "builder=240k, verifier=80k (builder measured D) <!-- mine -->")
        self.assertEqual(build_pace.with_builder("", "240k", "D"), "builder=240k (builder measured D)")

    def test_record_pools_the_tasks_and_writes_the_models_figures(self) -> None:
        home = self.home()
        run = self.build(b"task-1\tdone\ta\t250000\tT\t\t1\t1\n", [("task-1", "running", "09:00"),
                                                                  ("task-1", "done", "09:22")], model="opus")
        said = build_pace.record(run, str(home))
        self.assertEqual(said, "council: the next build's quote uses about 250k tokens (could reach 250k) and 22 "
                               "minutes a task on opus, from 1 task")
        self.assertEqual(config.checks_take(home, config.TASKS_TAKE), 22)
        self.assertIn("on opus, could reach 22", config.checks_measured(home, config.TASKS_TAKE))
        self.assertEqual([p[0] for p in config.pairs(config.pref(home, "estimates").said)], ["builder", "verifier"])
        self.assertEqual(config.problems(home), [])
        later = self.build(b"task-1\tdone\ta\t150000\tT\t\t1\t1\ntask-2\tdone\tb\t500000\tT\t\t1\t1\n",
                           name="100000", model="opus")
        self.assertIn("about 250k tokens (could reach 500k) and 22 minutes a task on opus, from 3 tasks",
                      build_pace.record(later, str(home)))           # the median of 150k, 250k and 500k
        self.assertEqual(config.estimate_tokens(config.pairs(config.pref(home, "estimates").said)[0][2]), 250000)
        self.assertEqual([(r.run[11:17], r.task, r.model) for r in pace_file.rows(home)],
                         [("090000", "task-1", "opus"), ("100000", "task-1", "opus"), ("100000", "task-2", "opus")])
        self.assertEqual(build_pace.record(later, str(home)).rsplit(" ", 3)[1:], ["from", "3", "tasks"])

    def test_another_model_pools_apart(self) -> None:
        home = self.home()
        build_pace.record(self.build(b"task-1\tdone\ta\t400000\tT\t\t1\t1\n", model="opus"), str(home))
        said = build_pace.record(self.build(b"task-1\tdone\ta\t100000\tT\t\t1\t1\n", name="100000"), str(home))
        self.assertIn("about 100k tokens (could reach 100k) a task on inherit, from 1 task", said)
        self.assertIn("builder measured", config.written(home, "estimates"))
        self.assertTrue(config.checks_measured(home, "estimates").endswith("on inherit, could reach 100k"))

    def test_fix_mode_no_figure_or_no_config_writes_nothing(self) -> None:
        home = self.home(b"# C\n")
        fix = self.build(b"task-1\tdone\ta\t250000\tT\t\t1\t1\n", given=".council/reviews/2026-12-08-x.md")
        self.assertEqual(build_pace.record(fix, str(home)), "")
        run = self.build(b"task-1\tdone\t\t\tT\t\t1\t0\n", name="100000")
        self.assertEqual(build_pace.record(run, str(home)), "")
        self.assertEqual((home / "council.config.md").read_bytes(), b"# C\n")
        self.assertFalse(pace_file.path(home).exists())
        (home / "council.config.md").unlink()                   # the same run, now with a figure and no config
        (run / "seats.tsv").write_bytes(SEATS + b"task-1\tdone\ta\t250000\tT\t\t1\t1\n")
        self.assertEqual(build_pace.record(run, str(home)), "")
        self.assertFalse((home / "council.config.md").exists())


class PaceFileTest(support.Scratch):
    def test_each_model_keeps_its_last_twenty_and_a_run_read_again_replaces_its_rows(self) -> None:
        home = self.tmp
        old = [pace_file.Row("D", "r%02d" % n, "task-1", "opus", n, None) for n in range(25)]
        pace_file.add(home, old + [pace_file.Row("D", "s", "task-1", "sonnet", 7, 3.5)])
        kept = pace_file.rows(home)
        self.assertEqual([r.tokens for r in kept if r.model == "opus"], list(range(5, 25)))
        self.assertEqual([(r.tokens, r.minutes) for r in kept if r.model == "sonnet"], [(7, 3.5)])
        pace_file.add(home, [pace_file.Row("E", "s", "task-1", "sonnet", 9, None)])
        self.assertEqual([(r.date, r.tokens) for r in pace_file.rows(home) if r.model == "sonnet"], [("E", 9)])

    def test_the_model_a_note_names(self) -> None:
        self.assertEqual([pace_file.measured_on(n) for n in ("2026-12-08 on Opus, could reach 30", "2026-12-08", "")],
                         ["opus", "", ""])

    def test_an_older_six_column_file_reads_as_builder_rows(self) -> None:
        home = self.tmp
        pace_file.path(home).write_bytes(b"date\trun\ttask\tmodel\ttokens\tminutes\n"
                                         b"D\tr1\ttask-1\topus\t200000\t20.0\nD\tr1\ttask-2\topus\t\t\n")
        self.assertEqual(pace_file.rows(home), [pace_file.Row("D", "r1", "task-1", "opus", 200000, 20.0)])
        pace_file.add(home, [pace_file.Row("E", "r2", "run", "opus", 400000, 12.0, "review", 90000)])
        self.assertEqual(pace_file.path(home).read_bytes().decode().splitlines(),
                         ["date\trun\ttask\tmodel\ttokens\tminutes\tkind\tchair",
                          "D\tr1\ttask-1\topus\t200000\t20.0\tbuilder\t",
                          "E\tr2\trun\topus\t400000\t12.0\treview\t90000"])

    def test_each_kind_keeps_its_own_twenty_and_a_run_replaces_only_its_kind(self) -> None:
        home = self.tmp
        tasks = [pace_file.Row("D", "b%02d" % n, "task-1", "opus", n + 1, None) for n in range(20)]
        runs = [pace_file.Row("D", "r%02d" % n, "run", "opus", n + 1, 5.0, "review", 1000) for n in range(22)]
        pace_file.add(home, tasks + runs)
        kept = pace_file.rows(home)
        self.assertEqual(len(pace_file.pooled(kept, pace_file.BUILDER, "opus")), 20)
        self.assertEqual([r.tokens for r in pace_file.pooled(kept, "review", "opus")], list(range(3, 23)))
        pace_file.add(home, [pace_file.Row("E", "b05", "run", "opus", 7, 1.0, "implement", None)])
        kept = pace_file.rows(home)
        self.assertEqual([(r.kind, r.task) for r in kept if r.run == "b05"],
                         [("builder", "task-1"), ("implement", "run")])
        self.assertEqual(pace_file.pooled(kept, "review", "sonnet"), [])


class StatusPaceTest(support.Scratch):
    def snap(self, seats: dict[str, str], planned: tuple[str, ...] = (), mode: str = "council-implement",
             notes: dict[str, str] | None = None) -> dict:
        return {"run": {"mode": mode}, "seats": [{"slug": s, "state": v, "note": (notes or {}).get(s, "")}
                                                 for s, v in seats.items()],
                "plan": {"seats": {s: {"disposition": "selected"} for s in planned}}}

    def test_tasks_done_of_planned_and_the_time_left(self) -> None:
        home = self.tmp
        snap = self.snap({"task-1": "done", "task-2": "running", "reader": "queued"}, ("task-1", "task-2", "task-3"))
        self.assertEqual(status_pace.left(snap, home, True, "build"), {"done": 1, "total": 3, "minutes": 65})
        (home / "council.config.md").write_bytes(b"- checks take: 5 min\n")
        self.assertEqual(status_pace.left(snap, home, True, "build")["minutes"], 2 * (25 + 5) + 15)

    def test_measured_task_minutes_hold_the_checks_which_count_once_at_the_end(self) -> None:
        home = self.tmp
        snap = self.snap({"task-1": "done"}, ("task-1", "task-2", "task-3"))
        (home / "council.config.md").write_bytes(b"- tasks take: 40 min (measured D on opus, could reach 60)\n"
                                                 b"- checks take: 5 min\n- models: builder=opus\n")
        self.assertEqual(status_pace.left(snap, home, True, "build")["minutes"], 2 * 40 + 5 + 15)
        self.assertEqual(status_pace.left(snap, home, True, "prepare")["minutes"], 2 * 40 + 2 * 5 + 15)
        (home / "council.config.md").write_bytes(b"- tasks take: 40 min (measured D on opus, could reach 60)\n"
                                                 b"- checks take: 5 min\n- models: builder=sonnet\n")
        self.assertEqual(status_pace.left(snap, home, True, "build")["minutes"], 2 * (25 + 5) + 15)
        (home / "council.config.md").write_bytes(b"- tasks take: 40 min\n- checks take: 5 min\n")   # by hand
        self.assertEqual(status_pace.left(snap, home, True, "build")["minutes"], 2 * 40 + 5 + 15)

    def test_a_needs_stop_is_not_done_and_a_blocked_task_is_finished(self) -> None:
        snap = self.snap({"task-1": "done", "task-2": "done", "task-3": "blocked"}, ("task-1", "task-2", "task-3"),
                         notes={"task-2": "NEEDS: which colour?"})
        self.assertEqual(status_pace.left(snap, self.tmp, True, "build"), {"done": 2, "total": 3, "minutes": 40})

    def test_only_an_open_build_at_its_tasks(self) -> None:
        snap = self.snap({"task-1": "done"}, ("task-1",))
        self.assertIsNone(status_pace.left(snap, self.tmp, False, "build"))
        self.assertIsNone(status_pace.left(snap, self.tmp, True, "challenge"))
        self.assertIsNone(status_pace.left(self.snap({"task-1": "done"}, mode="council-review"), self.tmp, True,
                                           "build"))
        self.assertIsNone(status_pace.left(self.snap({}), self.tmp, True, "build"))
        skipped = self.snap({"task-1": "done", "task-2": "skipped"}, ("task-1", "task-2"))
        self.assertEqual(status_pace.left(skipped, self.tmp, True, "build")["total"], 1)

    def test_a_time_to_come_in_words(self) -> None:
        self.assertEqual([duration(m) for m in (40, 90, 91, 105, 960)],
                         ["40 min", "90 min", "1.5 hours", "2 hours", "16 hours"])

    def test_a_long_line_is_cut_before_the_builds_progress_never_in_it(self) -> None:
        build = {"done": 12, "total": 14, "minutes": 960}
        for size in range(150, 260, 7):
            reading = {"run": {"project": "P"}, "state": {"key": "running", "summary": "x" * size, "label": "L"},
                       "attention": [], "progress": {"build": build}}
            line = status_card.notification_line(reading)
            self.assertTrue(line.endswith(" · task 12 of 14 done · about 16 hours left"), line)
            self.assertLessEqual(len(line), 200, size)
        self.assertEqual(status_card.build_said(reading), "task 12 of 14 done · about 16 hours left")


if __name__ == "__main__":
    import unittest
    unittest.main()

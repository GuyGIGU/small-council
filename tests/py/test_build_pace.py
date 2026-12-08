"""A build's measured pace (D81): its tasks' tokens and minutes at a complete close, their median written to the
config's `- estimates:` builder= role and `- tasks take:` line, and the status line's tasks done and time left."""
from __future__ import annotations

from pathlib import Path

import support

from council.commands import build_pace
from council.records import config
from council.views import status_pace
from council.views.words import duration

SEATS = b"slug\tstate\tagent\ttokens\tupdated\tnote\tagents\treported\n"
EVENTS = b"schema\tseq\tat\ttype\tsubject\tvalue\tdetail\n"


class BuildPaceTest(support.Scratch):
    def build(self, seats: bytes = b"", moves: list[tuple[str, str, str]] = ()) -> Path:
        """A build run with these seats.tsv rows and these seat.updated events (slug, state, UTC minute)."""
        run = self.run_folder("2026-12-08-090000-council-implement")
        (run / "session-state.md").write_bytes(b"status: in-progress\nmode: council-implement\nphase: build\n")
        (run / "seats.tsv").write_bytes(SEATS + seats)
        rows = "".join("1\t%d\t2026-12-08T%s:00Z\tseat.updated\t%s\t%s\t\n" % (n, at, slug, state)
                       for n, (slug, state, at) in enumerate(moves, 1))
        (run / "events.tsv").write_bytes(EVENTS + rows.encode())
        return run

    def test_tokens_are_each_build_seats_whole_figure(self) -> None:
        run = self.build(b"task-1\tdone\ta\t200000\tT\t\t1\t1\n"
                         b"task-2\tdone\tb\t400000\tT\t\t2\t2\n"       # two builders on one task: their sum
                         b"task-3\tdone\tc\t90000\tT\t\t2\t1\n"        # one run's usage missing: no whole figure
                         b"task-4\tdone\t\t\tT\t\t1\t0\n"              # no usage at all
                         b"reader\tdone\tr\t300000\tT\t\t1\t1\n")      # not a build seat
        self.assertEqual(sorted(build_pace.tokens(run)), [200000, 400000])

    def test_minutes_sum_each_builders_start_to_its_finish(self) -> None:
        run = self.build(moves=[("task-1", "queued", "09:00"), ("task-1", "running", "09:01"),
                                ("task-1", "running", "09:02"), ("task-1", "done", "09:21"),
                                ("task-2", "running", "09:30"), ("task-2", "done", "09:40"),
                                ("task-2", "queued", "09:45"), ("task-2", "running", "09:50"),
                                ("task-2", "done", "10:04"), ("task-3", "running", "10:10"),
                                ("reader", "running", "10:00"), ("reader", "done", "10:30")])
        self.assertEqual(sorted(round(m) for m in build_pace.minutes(run)), [20, 24])   # task-3 never finished

    def test_no_event_stream_has_no_minutes(self) -> None:
        run = self.build()
        (run / "events.tsv").unlink()
        self.assertEqual(build_pace.minutes(run), [])

    def test_the_median(self) -> None:
        self.assertEqual((build_pace.median([30, 10, 20]), build_pace.median([10, 40]), build_pace.median([])),
                         (20.0, 25.0, None))

    def test_builder_replaces_its_piece_and_keeps_the_other_roles(self) -> None:
        said = build_pace.with_builder(config.pref_of("- estimates: verifier=80k, Builder = 450k, builder=9k (old)"),
                                       "240k", "2026-12-08")
        self.assertEqual(said, "verifier=80k, builder=240k (builder measured 2026-12-08)")
        self.assertEqual(build_pace.with_builder(config.pref_of("- estimates: verifier=80k"), "240k", "D"),
                         "builder=240k, verifier=80k (builder measured D)")
        self.assertEqual(build_pace.with_builder(None, "240k", "D"), "builder=240k (builder measured D)")

    def test_record_writes_both_lines_and_says_one(self) -> None:
        run = self.build(b"task-1\tdone\ta\t250000\tT\t\t1\t1\n",
                         [("task-1", "running", "09:00"), ("task-1", "done", "09:22")])
        home = self.tmp / ".council"
        (home / "council.config.md").write_bytes(b"# C\n\n## Run preferences\n- estimates: verifier=80k\n"
                                                 b"- checks take: 5 min\n")
        said = build_pace.record(run, str(home))
        self.assertIn("the next build's quote uses about 250k tokens and 22 minutes a task", said)
        self.assertEqual(config.checks_take(home, config.TASKS_TAKE), 22)
        self.assertEqual(config.estimate_tokens(config.pairs(config.pref(home, "estimates").said)[0][2]), 250000)
        self.assertEqual([p[0] for p in config.pairs(config.pref(home, "estimates").said)], ["builder", "verifier"])
        self.assertEqual(config.problems(home), [])

    def test_record_with_no_figure_or_no_config_writes_nothing(self) -> None:
        run = self.build(b"task-1\tdone\t\t\tT\t\t1\t0\n")
        home = self.tmp / ".council"
        (home / "council.config.md").write_bytes(b"# C\n")
        self.assertEqual(build_pace.record(run, str(home)), "")
        self.assertEqual((home / "council.config.md").read_bytes(), b"# C\n")
        (home / "council.config.md").unlink()                   # the same run, now with a figure and no config
        (run / "seats.tsv").write_bytes(SEATS + b"task-1\tdone\ta\t250000\tT\t\t1\t1\n")
        self.assertEqual(build_pace.record(run, str(home)), "")
        self.assertFalse((home / "council.config.md").exists())


class StatusPaceTest(support.Scratch):
    def snap(self, seats: dict[str, str], planned: tuple[str, ...] = (), mode: str = "council-implement") -> dict:
        return {"run": {"mode": mode}, "seats": [{"slug": s, "state": v} for s, v in seats.items()],
                "plan": {"seats": {s: {"disposition": "selected"} for s in planned}}}

    def test_tasks_done_of_planned_and_the_time_left(self) -> None:
        home = self.tmp
        snap = self.snap({"task-1": "done", "task-2": "running", "reader": "queued"}, ("task-1", "task-2", "task-3"))
        self.assertEqual(status_pace.left(snap, home, True, "build"), {"done": 1, "total": 3, "minutes": 65})
        (home / "council.config.md").write_bytes(b"- tasks take: 40 min\n- checks take: 5 min\n")
        self.assertEqual(status_pace.left(snap, home, True, "build")["minutes"], 2 * 45 + 15)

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


if __name__ == "__main__":
    import unittest
    unittest.main()

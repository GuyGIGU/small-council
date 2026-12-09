"""Which build tasks may run together (records/waves.py, D82): Touches entries, clashes, waves and the count left."""
from __future__ import annotations

import unittest

import support

from council.records import config, tasks, waves

config.hush()          # the note on stderr for a line it can't read is test_config's business


def plan(*each: tuple) -> list[tasks.Task]:
    """A plan of tasks, each (number, touches or None for no row, depends)."""
    text = "## Task Sequence\n"
    for number, touches, depends in each:
        text += "### %d. Task %d\n| Field | Value |\n|---|---|\n" % (number, number)
        text += "" if touches is None else "| Touches | %s |\n" % touches
        text += "| Depends on | %s |\n" % depends
    return tasks.read(text)


class EntriesTest(unittest.TestCase):
    def test_paths_folders_and_notes(self) -> None:
        self.assertEqual(waves.entries("`src/A.py`, ./src/b.py (new); docs/"), ["src/a.py", "src/b.py", "docs"])
        self.assertEqual(waves.entries("`game/my file.py`"), ["game/my file.py"])
        self.assertEqual(waves.entries("src/*.py"), ["src"])
        self.assertEqual(waves.entries("src/x.py:10-20"), ["src/x.py"])

    def test_what_is_no_path_is_everything(self) -> None:
        self.assertEqual(waves.entries(None), [waves.EVERYTHING])
        self.assertEqual(waves.entries("one scenario"), [waves.EVERYTHING])
        self.assertEqual(waves.entries("about 29 test files, src/a.py"), [waves.EVERYTHING, "src/a.py"])
        self.assertEqual(waves.entries("*.py"), [waves.EVERYTHING])

    def test_nothing_is_nothing(self) -> None:
        for cell in ("—", "none", "`-`"):
            self.assertEqual(waves.entries(cell), [], cell)

    def test_an_empty_cell_is_everything(self) -> None:
        for cell in ("", "  ", "``"):
            self.assertEqual(waves.entries(cell), [waves.EVERYTHING], repr(cell))


class ClashTest(unittest.TestCase):
    def test_overlaps(self) -> None:
        self.assertEqual(waves.met(["a.py"], ["a.py", "b.py"]), ["a.py"])
        self.assertEqual(waves.met(["game/tests"], ["game/tests/x.py"]), ["game/tests ~ game/tests/x.py"])
        self.assertEqual(waves.met(["game/test"], ["game/tests/x.py"]), [])
        self.assertEqual(waves.met([waves.EVERYTHING], ["a.py"]), ["an entry that is no path, so everything"])
        self.assertEqual(waves.met([], [waves.EVERYTHING]), [])

    def test_lockfiles_and_migrations_overlap_every_task(self) -> None:
        for path in ("package-lock.json", "web/yarn.lock", "Cargo.lock", "go.sum", "uv.lock", "db/migrations/0002.py",
                     "app/db/migrate/20261208_add.rb", "migrations"):
            self.assertEqual(len(waves.met([waves.entries(path)[0]], ["src/other.py"])), 1, path)
        self.assertEqual(waves.met(["src/migrate.py"], ["src/other.py"]), [])
        self.assertTrue(waves.covers(["src"], "src/a.py") and waves.covers([waves.EVERYTHING], "x.py"))
        self.assertFalse(waves.covers(["package-lock.json"], "src/a.py") or waves.covers(["src/a.py"], "src/ab.py"))
        found = plan((1, "a.py, poetry.lock", "—"), (2, "b.py", "—"))
        self.assertEqual(waves.clash(found, 1, 2).why, "overlap")

    def test_a_dependency_through_a_chain_clashes(self) -> None:
        found = plan((1, "a.py", "—"), (2, "b.py", "Task 1"), (3, "c.py", "Task 2"), (4, "d.py", "—"))
        self.assertEqual(waves.under(found, 3), {1, 2})
        self.assertEqual(waves.clash(found, 1, 3), waves.Clash("depends", []))
        self.assertIsNone(waves.clash(found, 1, 4))

    def test_shared_files_and_a_missing_row_clash(self) -> None:
        found = plan((1, "a.py, b.py", "—"), (2, "b.py", "—"), (3, None, "—"))
        self.assertEqual(waves.clash(found, 1, 2), waves.Clash("overlap", ["b.py"]))
        self.assertEqual(waves.clash(found, 1, 3).why, "overlap")
        self.assertEqual(waves.clash(found, 1, 9).why, "overlap")          # a task the plan doesn't hold


class WaveTest(unittest.TestCase):
    def test_ready_waits_for_every_dependency(self) -> None:
        found = plan((1, "a.py", "—"), (2, "b.py", "Task 1"), (3, "c.py", "Tasks 1, 2"))
        self.assertEqual(waves.ready(found, []), [1])
        self.assertEqual(waves.ready(found, [1]), [2])
        self.assertEqual(waves.ready(found, [1, 2]), [3])

    def test_together_takes_plan_order_up_to_the_limit(self) -> None:
        found = plan((1, "a.py", "—"), (2, "a.py", "—"), (3, "c.py", "—"), (4, "d.py", "—"), (5, "e.py", "—"))
        self.assertEqual(waves.together(found, [], [], 3), [1, 3, 4])
        self.assertEqual(waves.together(found, [], [], 1), [1])
        self.assertEqual(waves.together(found, [], [2], 3), [2, 3, 4])     # the started ones first

    def test_waves_left(self) -> None:
        free = plan((1, "a.py", "—"), (2, "b.py", "—"), (3, "c.py", "—"), (4, "d.py", "—"))
        self.assertEqual(waves.left(free, [], 3), 2)
        self.assertEqual(waves.left(free, [], 1), 4)
        self.assertEqual(waves.left(free, [1, 2, 3, 4], 3), 0)
        chain = plan((1, "a.py", "—"), (2, "b.py", "Task 1"), (3, "c.py", "Task 2"))
        self.assertEqual(waves.left(chain, [], 3), 3)
        stuck = plan((1, "a.py", "Task 7"), (2, "b.py", "—"))
        self.assertEqual(waves.left(stuck, [], 3), 2)                       # a task no wave reaches is one of its own


class BuildersTest(support.Scratch):
    def test_builders_at_once(self) -> None:
        def home(text: str):
            self.write(".council/council.config.md", text)
            return self.tmp / ".council"
        self.assertEqual(waves.builders_at_once(self.tmp / "none"), 3)
        self.assertEqual(waves.builders_at_once(home("- builders at once: 1\n")), 1)
        self.assertEqual(waves.builders_at_once(home("- Builders at once: 2  # small laptop\n")), 2)
        self.assertEqual(waves.builders_at_once(home("- builders at once: 4\n")), 3)
        self.assertEqual([(p.key, p.said) for p in config.problems(home("- builders at once: many\n"))],
                         [("builders at once", "many")])


if __name__ == "__main__":
    unittest.main()

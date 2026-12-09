"""council run open closes an older version's run in progress paused (D85); a close that fails in a way nobody
planned for leaves that run open, refused by run open with its next step (D19), and never leaves its close lock
held."""
from __future__ import annotations

from unittest import mock

import support

from council.commands import cli, run_close, run_open
from council.records import locks


class PauseOldTest(support.Scratch):
    def test_a_close_that_fails_unexpectedly_leaves_the_run_and_frees_its_lock(self) -> None:
        run = self.run_folder("2026-12-08-090000-plan")
        lock = run / "close.lock"

        def broken(args: cli.Args, words: list[str]) -> int:
            self.assertTrue(locks.acquire(lock))
            raise RuntimeError("a fault nobody planned for")

        folder = run.as_posix()
        with mock.patch("council.commands.resolve.open_runs", return_value=[folder]), \
                mock.patch("council.records.stages.old_path", return_value="it entered brief"), \
                mock.patch.object(run_close, "main", broken):
            self.assertEqual(run_open.pause_old(str(self.tmp / ".council"), str(self.tmp)), [])
        self.assertFalse(lock.exists())

    def test_another_process_lock_is_left_alone(self) -> None:
        lock = self.tmp / "close.lock"
        lock.mkdir()
        (lock / "owner").write_bytes(b"999999999\n")
        self.assertFalse(locks.release_mine(lock))
        self.assertTrue((lock / "owner").is_file())

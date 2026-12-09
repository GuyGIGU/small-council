"""The builders' copies folder by its real path (D82): <tmp>/council-copies named as Claude Code matches a permission
rule, never through an 8.3 short name (GUYCO~1) or a link, and council doctor reading a working folder listed either
way as the same folder."""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

import support

from council.commands import doctor_rules
from council.records import copies


def alias(test: support.Scratch, target: Path) -> Path:
    """Another name for target: its 8.3 short name on Windows when the volume keeps one, else a link to it."""
    if sys.platform == "win32":
        import ctypes
        buffer = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(str(target), buffer, 1024) and buffer.value != str(target):
            return Path(buffer.value)
    link = test.tmp / "temp-link"
    support.symlink_or_skip(test, link, target, directory=True)
    return link


class RootTest(support.Scratch):
    def setUp(self) -> None:
        super().setUp()
        self.real = self.tmp / "a long temporary folder name"
        self.real.mkdir()
        self.other = alias(self, self.real)

    def test_the_copies_folder_is_named_by_the_temporary_folders_real_path(self) -> None:
        with mock.patch("tempfile.gettempdir", return_value=str(self.other)):
            self.assertEqual(copies.root(), Path(os.path.realpath(str(self.real))) / copies.FOLDER)

    def test_doctor_counts_a_working_folder_listed_by_another_name_as_listed(self) -> None:
        home = str(self.tmp / ".council")
        with mock.patch("tempfile.gettempdir", return_value=str(self.other)), \
                mock.patch("council.records.home.council_home", return_value=home):
            listed = [home, str(self.other / copies.FOLDER)]
            self.assertEqual(doctor_rules.unlisted(listed), [])
            self.assertEqual(doctor_rules.unlisted([home]), [copies.root().as_posix()])

"""Tests for the reason a writer's folders are over their disk limit.

The gate's builds and the agents share it: how much the folders have grown
since the writer started, and how many files they hold. Sizes are checked
against du, so the count is held to another tool's.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_build_disk_watch import du

from tenx import gate
from tenx.gate import over_disk, written_in

MIB = 2**20


def fill(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))


class WrittenInTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_separate_folders_are_added_together(self):
        fill(self.root / "a" / "one.bin", MIB)
        fill(self.root / "b" / "deep" / "two.bin", 2 * MIB)
        a, b = self.root / "a", self.root / "b"
        self.assertEqual(written_in((a, b)), du(a) + du(b))

    def test_a_folder_inside_another_is_counted_once(self):
        fill(self.root / "sub" / "one.bin", MIB)
        fill(self.root / "two.bin", MIB)
        expected = du(self.root)
        self.assertEqual(written_in((self.root / "sub", self.root)), expected)
        self.assertEqual(written_in((self.root, self.root / "sub")), expected)

    def test_the_same_folder_named_twice_is_counted_once(self):
        fill(self.root / "one.bin", MIB)
        named = (self.root, self.root / "." / "", Path(str(self.root) + "/sub/.."))
        (self.root / "sub").mkdir()
        self.assertEqual(written_in(named), du(self.root))

    def test_too_many_files_in_any_folder_is_none(self):
        (self.root / "a").mkdir()
        (self.root / "b").mkdir()
        for n in range(6):
            (self.root / "b" / f"{n}").write_bytes(b"")
        with mock.patch.object(gate, "WORK_FOLDER_ENTRIES", 5):
            self.assertIsNone(written_in((self.root / "a", self.root / "b")))
            self.assertEqual(written_in((self.root / "a",)), 0)


class OverDiskTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_growth_within_the_limit_has_no_reason(self):
        before = written_in((self.root,))
        fill(self.root / "one.bin", MIB // 2)
        self.assertIsNone(over_disk((self.root,), before, MIB, "its folders"))

    def test_growth_past_the_limit_is_named_with_the_limit_and_place(self):
        before = written_in((self.root,))
        fill(self.root / "one.bin", 2 * MIB)
        self.assertEqual(
            over_disk((self.root,), before, MIB, "its folders"),
            "it wrote more than 1 MiB to its folders",
        )

    def test_what_was_there_before_does_not_count(self):
        fill(self.root / "old.bin", 3 * MIB)
        before = written_in((self.root,))
        fill(self.root / "new.bin", MIB // 2)
        self.assertIsNone(over_disk((self.root,), before, MIB, "its folders"))
        fill(self.root / "newer.bin", MIB)
        self.assertEqual(
            over_disk((self.root,), before, MIB, "its work folder"),
            "it wrote more than 1 MiB to its work folder",
        )

    def test_too_many_files_is_a_reason_whatever_their_size(self):
        for n in range(4):
            (self.root / f"{n}").write_bytes(b"")
        with mock.patch.object(gate, "WORK_FOLDER_ENTRIES", 3):
            self.assertEqual(
                over_disk((self.root,), 0, 10 * MIB, "its folders"),
                "it made more than 3 files in its folders",
            )


if __name__ == "__main__":
    unittest.main()

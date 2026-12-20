"""Tests for the reason a process tree is over a limit, shared by the gate and the agents."""

import unittest
from pathlib import Path
from unittest import mock

from tenx import gate
from tenx.gate import MEMORY_FOLDER_ENTRIES, over_limits

GIB = 2**30
FOLDERS = (Path("/tmp"), Path("/dev/shm"))


def look(held, running, pids=frozenset({7})):
    return mock.patch.object(gate, "tree_look", return_value=(held, running, set(pids)))


def files(count):
    return mock.patch.object(gate, "folder_files", return_value=count)


def used(count):
    return mock.patch.object(gate, "folder_bytes", return_value=count)


class OverLimitsTest(unittest.TestCase):
    def test_within_every_limit_there_is_no_reason(self):
        with look(4 * GIB, 1024), files(MEMORY_FOLDER_ENTRIES):
            self.assertIsNone(over_limits(7, 4 * GIB, 1024, FOLDERS))

    def test_memory_past_the_limit_is_named_with_the_limit(self):
        with look(4 * GIB + 1, 3), files(0):
            self.assertEqual(
                over_limits(7, 4 * GIB, 1024, FOLDERS),
                "its processes held more than 4 GiB of memory together",
            )

    def test_tasks_past_the_limit_are_named_with_the_limit(self):
        with look(0, 1025), files(0):
            self.assertEqual(
                over_limits(7, GIB, 1024, FOLDERS),
                "it ran more than 1,024 processes and threads at once",
            )

    def test_files_past_the_limit_are_named(self):
        with look(0, 1), files(100_001) as counted:
            self.assertEqual(
                over_limits(7, GIB, 1024, FOLDERS),
                "it made more than 100,000 files in its temporary folders in memory",
            )
        counted.assert_called_once_with({7}, FOLDERS)

    def test_a_limit_given_as_none_is_not_looked_at(self):
        with look(10 * GIB, 10_000), files(10**6) as counted:
            self.assertIsNone(over_limits(7, None, None))
        counted.assert_not_called()

    def test_memory_is_named_first_when_several_are_passed(self):
        with look(2 * GIB, 2000), files(10**6):
            self.assertEqual(
                over_limits(7, GIB, 1024, FOLDERS),
                "its processes held more than 1 GiB of memory together",
            )

    def test_a_folder_past_its_size_is_named_with_the_size(self):
        with look(0, 1), files(0), used(256 * 2**20 + 1) as read:
            self.assertEqual(
                over_limits(7, GIB, 1024, FOLDERS, 256 * 2**20),
                "it wrote more than 256 MiB to a temporary folder in memory",
            )
        read.assert_called_once_with({7}, FOLDERS)

    def test_a_folder_at_its_size_is_within_it(self):
        with look(0, 1), files(0), used(256 * 2**20):
            self.assertIsNone(over_limits(7, GIB, 1024, FOLDERS, 256 * 2**20))

    def test_without_a_size_the_bytes_are_not_looked_at(self):
        with look(0, 1), files(0), used(10 * GIB) as read:
            self.assertIsNone(over_limits(7, GIB, 1024, FOLDERS))
            self.assertIsNone(over_limits(7, GIB, 1024, (), 256 * 2**20))
        read.assert_not_called()

    def test_the_tree_is_looked_at_once(self):
        with look(0, 1) as looked, files(0):
            over_limits(42, GIB, 1024, FOLDERS)
        looked.assert_called_once_with(42)


if __name__ == "__main__":
    unittest.main()

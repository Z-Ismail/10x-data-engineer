"""Tests for the limits agents share when several run at the same time.

One agent may use a gate build's memory, processes and disk. Agents that
run together, such as the scouts, each get an equal share of those figures,
so that together they can never use more than one agent may.
"""

import unittest
from pathlib import Path
from unittest import mock

from tenx import engineer, gate
from tenx.engineer import AgentLimits, shared_limits
from tenx.gate import GIB

FOLDER = Path("/scouts")


class SharedLimitsTest(unittest.TestCase):
    def test_each_gets_an_equal_share(self):
        whole = AgentLimits(memory=8 * GIB, tasks=1024, disk=12 * GIB)
        self.assertEqual(shared_limits(4, FOLDER, whole), AgentLimits(2 * GIB, 256, 3 * GIB))
        self.assertEqual(shared_limits(2, FOLDER, whole), AgentLimits(4 * GIB, 512, 6 * GIB))

    def test_one_alone_keeps_the_whole(self):
        whole = AgentLimits(memory=5 * GIB, tasks=1000, disk=7)
        self.assertEqual(shared_limits(1, FOLDER, whole), whole)

    def test_shares_are_rounded_down(self):
        self.assertEqual(
            shared_limits(3, FOLDER, AgentLimits(memory=10, tasks=7, disk=11)),
            AgentLimits(memory=3, tasks=2, disk=3),
        )

    def test_together_they_never_pass_the_whole(self):
        for memory, tasks, disk in ((10, 7, 11), (4 * GIB + 1, 1031, 999), (1, 1, 1)):
            whole = AgentLimits(memory, tasks, disk)
            for count in range(1, 9):
                share = shared_limits(count, FOLDER, whole)
                with self.subTest(whole=whole, count=count):
                    self.assertLessEqual(count * share.memory, memory)
                    self.assertLessEqual(count * share.tasks, tasks)
                    self.assertLessEqual(count * share.disk, disk)

    def test_the_disk_is_read_once_from_the_folder(self):
        with mock.patch.object(engineer, "build_disk", return_value=1000) as read:
            limits = shared_limits(4, FOLDER, AgentLimits(memory=8, tasks=8))
        read.assert_called_once_with(FOLDER)
        self.assertEqual(limits, AgentLimits(memory=2, tasks=2, disk=250))

    def test_by_default_shares_one_agents_default(self):
        with (
            mock.patch.object(engineer, "build_memory", return_value=6 * GIB),
            mock.patch.object(engineer, "build_tasks", return_value=1024),
            mock.patch.object(engineer, "build_disk", return_value=400) as read,
        ):
            limits = shared_limits(4, FOLDER)
        read.assert_called_once_with(FOLDER)
        self.assertEqual(limits, AgentLimits(memory=3 * GIB // 2, tasks=256, disk=100))

    def test_a_count_that_is_not_a_whole_number_of_at_least_one_is_refused(self):
        whole = AgentLimits(memory=8, tasks=8, disk=8)
        for count in (0, -1, 1.5, True, "2", None):
            with self.subTest(count=count), self.assertRaises(ValueError) as caught:
                shared_limits(count, FOLDER, whole)
            self.assertEqual(
                str(caught.exception),
                f"count must be a whole number of at least 1, not {count!r}",
            )

    def test_a_scout_never_gets_less_memory_than_claude_code_needs(self):
        # Claude Code runs under a 1 GiB limit on each process and aborts
        # at 256 MiB; four scouts at once on the smallest default get 1 GiB.
        self.assertGreaterEqual(gate.BUILD_MEMORY_FLOOR // engineer.PARALLEL_SCOUTS, GIB)


if __name__ == "__main__":
    unittest.main()

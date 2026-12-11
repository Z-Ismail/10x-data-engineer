"""Tests for the default limits shared by runs that run at the same time.

A comparison runs several whole runs at once in one process. While they
run, every default limit (a build's memory, processes and disk, which the
agents and the contract's counting also take) is divided by their number,
so that together they can never use more than one build may.
"""

import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tenx import gate
from tenx.engineer import AgentLimits, shared_limits
from tenx.gate import GIB, build_disk, build_memory, build_tasks, share_limits

FOLDER = Path("/runs")


def machine(memory: int, processors: int, free: int):
    """Patches that make the computer have ``memory`` bytes, ``processors`` and ``free`` bytes."""
    pages = {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": memory // 4096}
    return (
        mock.patch.object(gate.os, "sysconf", side_effect=pages.__getitem__),
        mock.patch.object(gate.os, "cpu_count", return_value=processors),
        mock.patch.object(gate.shutil, "disk_usage", return_value=SimpleNamespace(free=free)),
    )


class ShareLimitsTest(unittest.TestCase):
    def setUp(self):
        for patch in machine(memory=16 * GIB, processors=200, free=1000):
            patch.start()
            self.addCleanup(patch.stop)

    def figures(self):
        return build_memory(), build_tasks(), build_disk(FOLDER)

    def test_without_a_share_the_whole(self):
        # Half of 16 GiB, eight per processor, half the free disk.
        self.assertEqual(self.figures(), (8 * GIB, 1600, 500))

    def test_each_default_is_divided_and_rounded_down(self):
        with share_limits(3):
            # 8,589,934,592 / 3 = 2,863,311,530.67; 1,600 / 3 = 533.3; 500 / 3 = 166.7.
            self.assertEqual(self.figures(), (2_863_311_530, 533, 166))
        with share_limits(2):
            self.assertEqual(self.figures(), (4 * GIB, 800, 250))

    def test_the_floor_is_divided_too(self):
        with mock.patch.object(gate.os, "sysconf", side_effect=OSError):
            self.assertEqual(build_memory(), 4 * GIB)
            with share_limits(4):
                self.assertEqual(build_memory(), GIB)

    def test_the_whole_comes_back_after_the_share(self):
        with share_limits(3):
            pass
        self.assertEqual(self.figures(), (8 * GIB, 1600, 500))

    def test_the_whole_comes_back_after_an_error(self):
        with self.assertRaises(RuntimeError), share_limits(3):
            raise RuntimeError("a run failed")
        self.assertEqual(self.figures(), (8 * GIB, 1600, 500))

    def test_a_share_inside_a_share_multiplies(self):
        with share_limits(3):
            with share_limits(2):
                # 8 GiB / 6 = 1,431,655,765.3; 1,600 / 6 = 266.7; 500 / 6 = 83.3.
                self.assertEqual(self.figures(), (1_431_655_765, 266, 83))
            self.assertEqual(self.figures(), (2_863_311_530, 533, 166))

    def test_every_thread_sees_the_share(self):
        seen = []
        with share_limits(4):
            worker = threading.Thread(target=lambda: seen.append(self.figures()))
            worker.start()
            worker.join()
        self.assertEqual(seen, [(2 * GIB, 400, 125)])

    def test_shares_from_two_threads_at_once_both_hold(self):
        inside, release = threading.Barrier(3), threading.Event()

        def share():
            with share_limits(2):
                inside.wait(timeout=10)
                release.wait(timeout=10)

        workers = [threading.Thread(target=share) for _ in range(2)]
        for worker in workers:
            worker.start()
        try:
            inside.wait(timeout=10)
            during = build_memory()
        finally:
            release.set()
            for worker in workers:
                worker.join()
        self.assertEqual(during, 2 * GIB)
        self.assertEqual(build_memory(), 8 * GIB)

    def test_a_count_that_is_not_a_whole_number_of_at_least_one_is_refused(self):
        for count in (0, -1, 1.5, True, "2", None):
            with self.subTest(count=count), self.assertRaises(ValueError), share_limits(count):
                pass
        self.assertEqual(self.figures(), (8 * GIB, 1600, 500))

    def test_an_agents_default_and_the_scouts_shares_follow_it(self):
        with share_limits(2):
            self.assertEqual(AgentLimits.default(), AgentLimits(memory=4 * GIB, tasks=800))
            # Four scouts in one of two runs: an eighth of the whole each.
            self.assertEqual(shared_limits(4, FOLDER), AgentLimits(GIB, 200, 62))

    def test_figures_given_explicitly_are_kept(self):
        given = AgentLimits(memory=8 * GIB, tasks=1024, disk=4000)
        with share_limits(4):
            self.assertEqual(shared_limits(1, FOLDER, given), given)
            # A memory limit of 50 bytes given, under the disk's 1000 / 2 / 4 / 2 = 62.
            self.assertEqual(gate.spill_limit(50, FOLDER), 50)


if __name__ == "__main__":
    unittest.main()

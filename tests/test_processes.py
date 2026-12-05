import tempfile
import unittest
from pathlib import Path

from tenx.processes import memory, tree, tree_memory, tree_usage


def rollup(anon, shmem, swap=0, file=5000):
    return (
        "55d0-7ffc ---p 00000000 00:00 0 [rollup]\n"
        f"Rss:  999999 kB\nPss:  888888 kB\nPss_Anon:  {anon} kB\n"
        f"Pss_File:  {file} kB\nPss_Shmem:  {shmem} kB\nSwapPss:  {swap} kB\n"
    )


def status(anon, shmem, swap=0):
    return f"Name:\tx\nVmRSS:\t999999 kB\nRssAnon:\t{anon} kB\nRssShmem:\t{shmem} kB\nVmSwap:\t{swap} kB\n"


class FakeProc:
    """A /proc with the processes it is given: pid -> (parent, group, rollup, status).

    ``threads`` gives a process's thread count in its stat line (pid ->
    count, or text standing for it); the others have one.
    """

    def __init__(self, processes, threads=None):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name)
        (self.path / "self").mkdir()
        for pid, (parent, group, roll, stat) in processes.items():
            folder = self.path / str(pid)
            folder.mkdir()
            # A command name with a space and a bracket, as a program may choose.
            count = (threads or {}).get(pid, 1)
            fields = f"S {parent} {group} {group} 0 -1 4194560 " + "0 " * 8 + f"20 0 {count} 0 77"
            if count is None:
                fields = f"S {parent} {group} {group} 0 -1"
            (folder / "stat").write_text(f"{pid} (evil) name) {fields}\n")
            if roll is not None:
                (folder / "smaps_rollup").write_text(roll)
            if stat is not None:
                (folder / "status").write_text(stat)

    def close(self):
        self.folder.cleanup()


class TreeTest(unittest.TestCase):
    def setUp(self):
        self.proc = FakeProc(
            {
                1: (0, 1, None, None),
                10: (1, 10, rollup(100, 0), None),  # the build
                11: (10, 10, rollup(200, 50), None),  # its child
                12: (11, 12, rollup(300, 0, swap=25), None),  # left its group
                13: (1, 10, rollup(400, 0), None),  # orphan that kept the group
                14: (1, 14, rollup(800, 0), None),  # someone else's
                15: (12, 15, rollup(16, 0), None),  # grandchild of a leaver
            }
        )
        self.addCleanup(self.proc.close)

    def test_the_tree_is_descendants_and_the_group(self):
        self.assertEqual(tree(10, self.proc.path), {10, 11, 12, 13, 15})

    def test_descendants_of_a_group_member_are_found(self):
        proc = FakeProc(
            {20: (1, 20, None, None), 21: (1, 20, None, None), 22: (21, 22, None, None)}
        )
        self.addCleanup(proc.close)
        self.assertEqual(tree(20, proc.path), {20, 21, 22})

    def test_the_total_counts_shares_of_anon_shared_and_swap(self):
        # 100 + (200 + 50) + (300 + 25) + 400 + 16 kB; file pages left out.
        self.assertEqual(tree_memory(10, self.proc.path), 1091 * 1024)

    def test_a_vanished_root_has_nothing(self):
        self.assertEqual(tree_memory(99, self.proc.path), 0)


class TasksTest(unittest.TestCase):
    """Every thread of every process in the tree counts, from one look."""

    def usage(self, threads):
        proc = FakeProc(
            {
                1: (0, 1, None, None),
                10: (1, 10, rollup(100, 0), None),  # the build
                11: (10, 10, rollup(200, 0), None),  # its child
                12: (11, 12, None, status(300, 0)),  # left its group
                13: (1, 10, rollup(400, 0), None),  # orphan that kept the group
                14: (1, 14, rollup(800, 0), None),  # someone else's
            },
            threads,
        )
        self.addCleanup(proc.close)
        return tree_usage(10, proc.path)

    def test_threads_of_the_tree_add_up(self):
        # 3 + 1 + 40 + 2; process 14's 500 are not the build's.
        self.assertEqual(self.usage({10: 3, 12: 40, 13: 2, 14: 500}), (1000 * 1024, 46))

    def test_a_process_without_a_thread_count_counts_as_one(self):
        self.assertEqual(self.usage({10: None, 11: "x", 12: 0})[1], 4)

    def test_the_memory_agrees_with_the_total_alone(self):
        proc = FakeProc({20: (1, 20, rollup(64, 8, swap=4), None)}, {20: 9})
        self.addCleanup(proc.close)
        self.assertEqual(tree_usage(20, proc.path), (tree_memory(20, proc.path), 9))

    def test_a_vanished_root_is_one_thread_holding_nothing(self):
        proc = FakeProc({1: (0, 1, None, None)})
        self.addCleanup(proc.close)
        self.assertEqual(tree_usage(99, proc.path), (0, 1))


class MemoryTest(unittest.TestCase):
    def check(self, roll, stat, expected):
        proc = FakeProc({30: (1, 30, roll, stat)})
        self.addCleanup(proc.close)
        self.assertEqual(memory(30, proc.path), expected)

    def test_the_rollup_is_used_when_it_has_the_fields(self):
        self.check(rollup(7, 3, swap=2), status(70, 30), 12 * 1024)

    def test_an_unreadable_rollup_falls_back_to_status(self):
        self.check(None, status(70, 30, swap=5), 105 * 1024)

    def test_a_rollup_without_the_split_falls_back_to_status(self):
        old = "Rss:  10 kB\nPss:  9 kB\nSwapPss:  0 kB\n"
        self.check(old, status(70, 30), 100 * 1024)

    def test_a_process_that_has_gone_is_none(self):
        self.check(None, None, None)

    def test_a_rollup_without_swap_counts_none(self):
        self.check("Pss_Anon:  4 kB\nPss_Shmem:  1 kB\n", None, 5 * 1024)


if __name__ == "__main__":
    unittest.main()

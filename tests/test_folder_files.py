"""Counting the files in a sandbox's in-memory folders from outside it."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_processes import FakeProc, rollup

from tenx.processes import folder_bytes, folder_files, tree_look, tree_usage

# The device every folder of the computer's own is on, and the sandbox's.
HOST, SANDBOX = 1, 2


def devices(proc, host=()):
    """``_device`` for a made-up ``proc``: a process's folders are the sandbox's own.

    Those named in ``host``, and every folder outside ``proc``, are the
    computer's; None stands for one that cannot be read.
    """

    def device(path):
        path = Path(path)
        if not path.is_relative_to(proc):
            return HOST
        return dict(host).get(path.name, SANDBOX)

    return mock.patch("tenx.processes._device", device)


class Counts:
    """os.statvfs answering ``(files, free)`` by the path's folder name."""

    def __init__(self, counts):
        self.counts = counts
        self.asked = []

    def __call__(self, path):
        self.asked.append(Path(path))
        name = Path(path).name
        if name not in self.counts:
            raise FileNotFoundError(path)
        files, free = self.counts[name]
        return os.statvfs_result((4096, 4096, 0, 0, 0, files, free, free, 0, 255))


class FolderFilesTest(unittest.TestCase):
    FOLDERS = (Path("/tmp"), Path("/var/tmp"), Path("/dev/shm"), Path("/home/me"))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.proc = Path(tmp.name)
        self.namespace("self", "mnt:[100]")

    def namespace(self, pid, name):
        (self.proc / str(pid) / "ns").mkdir(parents=True)
        (self.proc / str(pid) / "ns" / "mnt").symlink_to(name)

    def count(self, pids, counts, host=()):
        statvfs = Counts(counts)
        with mock.patch("tenx.processes.os.statvfs", statvfs), devices(self.proc, host):
            return folder_files(pids, self.FOLDERS, self.proc), statvfs.asked

    def test_adds_up_every_folder_less_its_own_entry(self):
        self.namespace(7, "mnt:[100]")  # bubblewrap's first process, outside
        self.namespace(8, "mnt:[200]")  # inside the sandbox
        counts = {"tmp": (1000, 900), "shm": (1000, 989), "me": (1000, 999)}
        total, asked = self.count({7, 8}, counts)
        # 99 + 10 + 0; /var/tmp's name is "tmp" too, so it counts 99 again.
        self.assertEqual(total, 99 + 99 + 10 + 0)
        self.assertEqual(
            asked, [self.proc / "8" / "root" / str(f).lstrip("/") for f in self.FOLDERS]
        )

    def test_none_when_no_process_is_inside(self):
        self.namespace(7, "mnt:[100]")
        self.assertEqual(self.count({7, 9}, {"tmp": (10, 0)}), (0, []))

    def test_a_process_that_has_gone_is_passed_over(self):
        self.namespace(8, "mnt:[200]")
        total, asked = self.count({5, 8}, {"tmp": (10, 4)})
        self.assertEqual(total, 5 + 5)
        self.assertTrue(all(path.is_relative_to(self.proc / "8" / "root") for path in asked))

    def test_a_folder_without_an_entry_limit_or_unreadable_counts_nothing(self):
        self.namespace(8, "mnt:[200]")
        self.assertEqual(self.count({8}, {"tmp": (0, 0), "shm": (5, 5)})[0], 0)

    def test_a_folder_that_is_still_the_computers_counts_nothing(self):
        self.namespace(8, "mnt:[200]")
        counts = {"tmp": (1000, 900), "shm": (1000, 989), "me": (1000, 500)}
        # /tmp and /var/tmp are both named "tmp"; only /dev/shm is the sandbox's.
        total, asked = self.count({8}, counts, {"tmp": HOST, "me": HOST})
        self.assertEqual(total, 10)
        self.assertEqual(asked, [self.proc / "8" / "root" / "dev" / "shm"])

    def test_a_folder_whose_device_cannot_be_read_counts_nothing(self):
        self.namespace(8, "mnt:[200]")
        counts = {"tmp": (1000, 900), "shm": (1000, 989)}
        self.assertEqual(self.count({8}, counts, {"tmp": None})[0], 10)

    def test_a_folder_the_computer_does_not_have_is_the_sandboxs(self):
        self.namespace(8, "mnt:[200]")
        inside = self.proc / "8" / "root"
        found = {inside / "dev" / "shm": SANDBOX}
        with (
            mock.patch("tenx.processes._device", found.get),
            mock.patch("tenx.processes.os.statvfs", Counts({"shm": (1000, 989)})),
        ):
            self.assertEqual(folder_files({8}, self.FOLDERS, self.proc), 10)

    def test_nothing_when_its_own_namespace_cannot_be_read(self):
        os.remove(self.proc / "self" / "ns" / "mnt")
        self.namespace(8, "mnt:[200]")
        self.assertEqual(self.count({8}, {"tmp": (10, 0)}), (0, []))


class Blocks:
    """os.statvfs answering ``(blocks, free)`` by the path's folder name, in 1 KiB fragments.

    The preferred block size is given as 4 KiB, so a count read in it
    rather than in fragments comes out four times too large.
    """

    def __init__(self, counts):
        self.counts = counts

    def __call__(self, path):
        name = Path(path).name
        if name not in self.counts:
            raise FileNotFoundError(path)
        blocks, free = self.counts[name]
        return os.statvfs_result((4096, 1024, blocks, free, free, 100, 50, 50, 0, 255))


class FolderBytesTest(unittest.TestCase):
    FOLDERS = FolderFilesTest.FOLDERS
    setUp = FolderFilesTest.setUp
    namespace = FolderFilesTest.namespace

    def used(self, pids, counts, host=()):
        with mock.patch("tenx.processes.os.statvfs", Blocks(counts)), devices(self.proc, host):
            return folder_bytes(pids, self.FOLDERS, self.proc)

    def test_the_fullest_folder_in_bytes(self):
        self.namespace(7, "mnt:[100]")
        self.namespace(8, "mnt:[200]")
        # /tmp and /var/tmp both answer as "tmp": 3,000 KiB used; /dev/shm 5,000; home 1.
        counts = {"tmp": (8000, 5000), "shm": (8000, 3000), "me": (8000, 7999)}
        self.assertEqual(self.used({7, 8}, counts), 5000 * 1024)

    def test_not_the_folders_added_up(self):
        self.namespace(8, "mnt:[200]")
        counts = {"tmp": (10, 6), "shm": (10, 6), "me": (10, 6)}
        self.assertEqual(self.used({8}, counts), 4 * 1024)

    def test_a_folder_that_is_still_the_computers_is_left_out(self):
        self.namespace(8, "mnt:[200]")
        counts = {"tmp": (8000, 1000), "shm": (8000, 7000), "me": (8000, 0)}
        self.assertEqual(self.used({8}, counts, {"tmp": HOST, "me": HOST}), 1000 * 1024)

    def test_nothing_when_no_process_is_inside_or_none_can_be_read(self):
        self.namespace(7, "mnt:[100]")
        self.assertEqual(self.used({7, 9}, {"tmp": (10, 0)}), 0)
        self.namespace(8, "mnt:[200]")
        self.assertEqual(self.used({8}, {}), 0)


class TreeLookTest(unittest.TestCase):
    def test_the_same_look_as_tree_usage_with_its_processes(self):
        proc = FakeProc(
            {
                1: (0, 1, None, None),
                10: (1, 10, rollup(100, 0), None),
                11: (10, 10, rollup(200, 50), None),
                14: (1, 14, rollup(800, 0), None),
            },
            threads={11: 3},
        )
        self.addCleanup(proc.close)
        held, running, pids = tree_look(10, proc.path)
        self.assertEqual((held, running), tree_usage(10, proc.path))
        self.assertEqual(held, (100 + 250) * 1024)
        self.assertEqual(pids, {10, 11})


@unittest.skipUnless(Path("/proc/self/ns/mnt").exists(), "needs Linux")
class ThisProcessTest(unittest.TestCase):
    def test_its_own_namespace_is_never_counted(self):
        self.assertEqual(folder_files({os.getpid()}, (Path("/tmp"),)), 0)


if __name__ == "__main__":
    unittest.main()

"""Tests for the gate watching how much a running build writes in all.

No file a build writes can grow past its disk limit, but a model could
write many files under it. While a build runs, the gate looks at how much
its work folder has grown since it started, and stops the build, with every
process it started, once that passes the limit or the folder holds more
than the gate's number of files.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tenx import gate
from tenx.gate import GIB, size_text, written

MIB = 2**20


def du(folder: Path) -> int:
    """What ``du`` says the folder's contents take, less the folder itself."""
    total = subprocess.run(
        ["du", "-s", "-B1", str(folder)], capture_output=True, text=True, check=True
    ).stdout.split()[0]
    return int(total) - os.stat(folder).st_blocks * 512


class WrittenTest(unittest.TestCase):
    """What a folder's contents take on disk, counted as du counts them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_files_and_folders_as_du_counts_them(self):
        (self.root / "a" / "b").mkdir(parents=True)
        (self.root / "one.bin").write_bytes(os.urandom(100_000))
        (self.root / "a" / "b" / "two.bin").write_bytes(os.urandom(3 * MIB))
        (self.root / "a" / "empty").write_bytes(b"")
        self.assertEqual(written(self.root), du(self.root))
        self.assertGreaterEqual(written(self.root), 3 * MIB + 100_000)

    def test_a_sparse_file_counts_only_what_it_holds(self):
        with open(self.root / "sparse.bin", "wb") as out:
            out.truncate(GIB)
            out.write(os.urandom(4096))
        self.assertLess(written(self.root), MIB)
        self.assertEqual(written(self.root), du(self.root))

    def test_a_file_with_two_names_counts_once(self):
        (self.root / "one.bin").write_bytes(os.urandom(MIB))
        os.link(self.root / "one.bin", self.root / "two.bin")
        self.assertEqual(written(self.root), du(self.root))
        self.assertLess(written(self.root), 2 * MIB)

    def test_links_are_not_followed(self):
        with tempfile.TemporaryDirectory() as outside:
            (Path(outside) / "big.bin").write_bytes(os.urandom(4 * MIB))
            (self.root / "file").symlink_to(Path(outside) / "big.bin")
            (self.root / "folder").symlink_to(outside)
            self.assertLess(written(self.root), MIB)

    def test_none_past_the_number_of_files(self):
        for n in range(10):
            (self.root / f"f{n}").write_bytes(b"")
        with mock.patch.object(gate, "WORK_FOLDER_ENTRIES", 10):
            self.assertEqual(written(self.root), 0)
            (self.root / "f10").write_bytes(b"")
            self.assertIsNone(written(self.root))

    def test_a_missing_folder_has_nothing(self):
        self.assertEqual(written(self.root / "missing"), 0)


class SizeTextTest(unittest.TestCase):
    def test_sizes(self):
        cases = {0: "0 bytes", 512: "512 bytes", MIB: "1 MiB", 3 * GIB // 2: "1.5 GiB"}
        for count, text in cases.items():
            with self.subTest(count=count):
                self.assertEqual(size_text(count), text)


if __name__ == "__main__":
    unittest.main()

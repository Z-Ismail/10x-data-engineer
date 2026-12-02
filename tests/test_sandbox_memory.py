"""Size limits on the sandbox's in-memory folders."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tenx.sandbox import MEMORY_FOLDER_FLOOR, memory_folder_size, sizes_folders

GIB = 1024**3


def fake_memory(total: int):
    """os.sysconf answering for a computer with ``total`` bytes of memory."""
    values = {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": total // 4096}
    return mock.patch("tenx.sandbox.os.sysconf", side_effect=lambda name: values[name])


class MemoryFolderSizeTest(unittest.TestCase):
    def test_a_sixteenth_of_the_memory(self):
        with fake_memory(32 * GIB):
            self.assertEqual(memory_folder_size(), 2 * GIB)
        with fake_memory(8 * GIB):
            self.assertEqual(memory_folder_size(), 512 * 1024**2)

    def test_never_below_the_floor(self):
        self.assertEqual(MEMORY_FOLDER_FLOOR, 256 * 1024**2)
        with fake_memory(2 * GIB):
            self.assertEqual(memory_folder_size(), 256 * 1024**2)
        with fake_memory(16 * 256 * 1024**2):
            self.assertEqual(memory_folder_size(), 256 * 1024**2)
        with fake_memory(16 * 256 * 1024**2 + 16 * 4096):
            self.assertEqual(memory_folder_size(), 256 * 1024**2 + 4096)

    def test_the_floor_where_the_memory_cannot_be_read(self):
        with mock.patch("tenx.sandbox.os.sysconf", side_effect=ValueError("no such name")):
            self.assertEqual(memory_folder_size(), MEMORY_FOLDER_FLOOR)

    def test_this_computer_agrees_with_its_own_memory_count(self):
        # Read another way: /proc/meminfo gives the memory in KiB.
        with open("/proc/meminfo", encoding="ascii") as meminfo:
            kib = int(next(line for line in meminfo if line.startswith("MemTotal:")).split()[1])
        self.assertAlmostEqual(
            memory_folder_size(), max(MEMORY_FOLDER_FLOOR, kib * 1024 // 16), delta=1024**2
        )


class SizesFoldersTest(unittest.TestCase):
    def fake(self, help_text: str, setuid: bool = False) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        program = Path(tmp.name) / "bwrap"
        program.write_text(f"#!/bin/sh\ncat <<'EOF'\n{help_text}\nEOF\n", encoding="utf-8")
        mode = program.stat().st_mode | stat.S_IXUSR
        program.chmod(mode | (stat.S_ISUID if setuid else 0))
        if setuid and not program.stat().st_mode & stat.S_ISUID:
            self.skipTest("this file system does not keep the setuid bit")
        return str(program)

    def test_a_bubblewrap_that_lists_size(self):
        text = "    --tmpfs DEST    Mount new tmpfs on DEST\n    --size BYTES    Set size"
        self.assertTrue(sizes_folders(self.fake(text)))

    def test_an_older_bubblewrap_without_it(self):
        text = "    --tmpfs DEST    Mount new tmpfs on DEST\n    --perms OCTAL   Set permissions"
        self.assertFalse(sizes_folders(self.fake(text)))

    def test_size_named_only_inside_another_line_does_not_count(self):
        text = "    --perms OCTAL   Set permissions; see --size\n    --sizes   other"
        self.assertFalse(sizes_folders(self.fake(text)))

    def test_a_setuid_bubblewrap_refuses_size(self):
        self.assertFalse(sizes_folders(self.fake("    --size BYTES    Set size", setuid=True)))

    def test_a_missing_program(self):
        self.assertFalse(sizes_folders("/nonexistent/bwrap"))

    @unittest.skipUnless(os.path.exists("/usr/bin/bwrap"), "needs bubblewrap")
    def test_the_installed_bubblewrap_matches_its_version(self):
        version = subprocess.run(
            ["/usr/bin/bwrap", "--version"], capture_output=True, text=True, check=False
        ).stdout.split()[-1]
        numbers = tuple(int(part) for part in version.split(".")[:2])
        setuid = bool(os.stat("/usr/bin/bwrap").st_mode & stat.S_ISUID)
        self.assertEqual(sizes_folders("/usr/bin/bwrap"), numbers >= (0, 7) and not setuid)


if __name__ == "__main__":
    unittest.main()

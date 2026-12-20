"""Size limits on the sandbox's in-memory folders."""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from test_gate_sandbox import needs_sandbox

from tenx.sandbox import (
    MEMORY_FOLDER_FLOOR,
    Mounts,
    SandboxError,
    default_sandbox,
    memory_folder_size,
    python_folders,
    sizes_folders,
)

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


# Tries each in-memory folder inside the sandbox and writes what happened.
PROBE = """
import errno, json, multiprocessing, os, sys

found = {}
for folder in sys.argv[2:]:
    try:
        with open(os.path.join(folder, "fill"), "wb") as out:
            for _ in range(16):
                out.write(bytes(1024 * 1024))
        found[folder] = "wrote 16 MiB"
    except OSError as error:
        found[folder] = errno.errorcode[error.errno]
    if os.path.exists(os.path.join(folder, "fill")):
        os.remove(os.path.join(folder, "fill"))
with open("/dev/null", "w") as null:
    null.write("still a device")
lock = multiprocessing.Lock()
lock.acquire()
found["semaphore"] = "ok"
with open(sys.argv[1], "w") as report:
    json.dump(found, report)
"""


@needs_sandbox
class RealSandboxTest(unittest.TestCase):
    """The folders in the real sandbox, sized at 8 MiB so a 16 MiB write cannot fit."""

    def run_probe(self, size: int | None) -> dict:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home, work, hidden, covered = (root / name for name in ("home", "w", "secret", "run"))
        for folder in (home, work, hidden, covered):
            folder.mkdir()
        sandbox = replace(default_sandbox(), home=home, covered=(covered,), memory_folder_size=size)
        folders = [str(home), "/tmp", "/var/tmp", "/dev/shm", "/dev", str(hidden), str(covered)]
        command = [sys.executable, "-I", "-c", PROBE, str(work / "found.json"), *folders]
        mounts = Mounts(workspace=work, hidden=(hidden,), read_only=python_folders())
        subprocess.run(sandbox.command(command, mounts), check=True, timeout=60)
        return json.loads((work / "found.json").read_text(encoding="utf-8"))

    def test_writable_folders_are_full_at_their_size_and_covers_are_read_only(self):
        if not sizes_folders(default_sandbox().executable):
            self.skipTest("this bubblewrap cannot size folders (before 0.7.0, or setuid)")
        found = self.run_probe(8 * 1024**2)
        for folder in list(found)[:4]:
            self.assertEqual(found[folder], "ENOSPC", folder)
        for folder in list(found)[4:7]:
            self.assertEqual(found[folder], "EROFS", folder)
        self.assertEqual(found["semaphore"], "ok")

    def test_without_a_size_the_writable_folders_take_more(self):
        found = self.run_probe(None)
        for folder in list(found)[:4]:
            self.assertEqual(found[folder], "wrote 16 MiB", folder)
        for folder in list(found)[4:7]:
            self.assertEqual(found[folder], "EROFS", folder)


# Stands in for bubblewrap: answers --help, and otherwise exits as asked.
FAKE_BWRAP = """#!/bin/sh
if [ "$1" = --help ]; then
  printf '%s\\n' {help!r}
  exit 0
fi
{run}
"""
SIZE_HELP = "    --size BYTES                 Set size of next argument (only for --tmpfs)"
REFUSES_SIZE = (
    'for a in "$@"; do [ "$a" = --size ] && echo "bwrap: Invalid size" >&2 && exit 1; done\nexit 0'
)


class DefaultSandboxSizesTest(unittest.TestCase):
    def sandbox(self, help_text: str, run: str = "exit 0"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        program = Path(tmp.name) / "bwrap"
        program.write_text(FAKE_BWRAP.format(help=help_text, run=run), encoding="utf-8")
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
        with (
            mock.patch("tenx.sandbox.which", return_value=str(program)),
            mock.patch("tenx.sandbox.landlock_abi", return_value=0),
            mock.patch("tenx.sandbox.seccomp.unix_socket_filter", return_value=None),
            fake_memory(8 * GIB),
        ):
            return default_sandbox(platform="linux")

    def test_sized_where_bubblewrap_can(self):
        sandbox = self.sandbox(SIZE_HELP)
        self.assertEqual(sandbox.memory_folder_size, 512 * 1024**2)
        self.assertIn(
            "; each of their temporary folders in memory holds at most 512 MiB;",
            sandbox.describe(),
        )
        # The kernel holds them; the look does not.
        self.assertIsNone(sandbox.watched_folder_size)

    def test_unsized_on_an_older_bubblewrap_held_by_the_look_and_the_report_says_so(self):
        sandbox = self.sandbox("    --tmpfs DEST                 Mount new tmpfs on DEST")
        self.assertIsNone(sandbox.memory_folder_size)
        with fake_memory(8 * GIB):
            self.assertEqual(sandbox.watched_folder_size, 512 * 1024**2)
            self.assertIn(
                "; each of their temporary folders in memory is held to 512 MiB by a look "
                "every half second, as this bubblewrap cannot size them (before 0.7.0, or "
                "setuid);",
                sandbox.describe(),
            )
        with fake_memory(2 * GIB):
            self.assertEqual(sandbox.watched_folder_size, MEMORY_FOLDER_FLOOR)
        with tempfile.TemporaryDirectory() as work:
            arguments = sandbox.command(["true"], Mounts(workspace=Path(work)))
        self.assertNotIn("--size", arguments)
        self.assertIn("--remount-ro", arguments)

    def test_a_bubblewrap_that_lists_size_but_fails_with_it_is_refused_at_start_up(self):
        with self.assertRaisesRegex(
            SandboxError, r"cannot set up a sandbox here \(bwrap: Invalid size\)"
        ):
            self.sandbox(SIZE_HELP, run=REFUSES_SIZE)

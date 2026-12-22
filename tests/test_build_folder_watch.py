"""Tests for the gate counting the files in a build's in-memory folders.

Empty files take the kernel's memory, which neither the folders' sizes nor
the limits on the build's processes count. While a sandboxed build runs,
the gate reads how many files its home, /tmp, /var/tmp and /dev/shm hold
together and stops the build once that passes the limit.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock

from test_gate_memory import needs_sandbox
from test_gate_timeout import PROMPTLY, gone, running

from tenx import gate
from tenx.gate import _build
from tenx.processes import folder_files, tree_look
from tenx.sandbox import Bubblewrap, Mounts, Unisolated, default_sandbox

# Small enough to pass quickly, well above the few folders bubblewrap makes
# in /tmp to mount the test's own folders on.
ENTRIES = 200
STOPPED = (
    f"the gate stopped the build: it made more than {ENTRIES} files in its "
    "temporary folders in memory\n"
)


def maker(token: str, folders: list[str], each: int, ready: Path | None = None) -> str:
    """Python code that makes ``each`` empty files in every folder, then waits.

    It writes ``ready`` once the files are made, prints ``done`` if not
    stopped, and makes a few files in its work folder, which do not count.
    """
    return f"""\
import os, time  # {token}
for folder in {folders!r}:
    for n in range({each}):
        open(os.path.join(folder, f"f{{n}}"), "w").close()
for n in range(5):
    open(f"work-{{n}}", "w").close()
if {str(ready)!r} != "None":
    open({str(ready)!r}, "w").close()
time.sleep(3)
print("done")
"""


@needs_sandbox
class FolderWatchTest(unittest.TestCase):
    """A sandboxed build is stopped once its in-memory folders hold too many files."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.work, home = root / "work", root / "home"
        self.work.mkdir()
        home.mkdir()
        self.sandbox = replace(default_sandbox(), home=home)
        # Three or four: on some computers /var/tmp leads to /tmp.
        self.folders = [str(path) for path in self.sandbox.memory_folders()]
        self.token = f"tenx-test-{uuid.uuid4().hex}"
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        for pid in running(self.token):
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

    def command(self, code: str) -> list[str]:
        command = [sys.executable, "-c", code]
        return self.sandbox.command(command, Mounts(workspace=self.work, network=False))

    def build(self, code: str, folders=None):
        folders = self.sandbox.memory_folders() if folders is None else folders
        started = time.monotonic()
        with mock.patch.object(gate, "MEMORY_FOLDER_ENTRIES", ENTRIES):
            result = _build(
                self.command(code),
                self.work,
                dict(os.environ),
                120,
                tasks=1024,
                memory_folders=folders,
            )
        self.assertLess(time.monotonic() - started, PROMPTLY)
        return result

    def test_many_files_across_the_folders_stop_the_build(self):
        each = ENTRIES // len(self.folders) + 10
        code, output = self.build(maker(self.token, self.folders, each))
        self.assertIsNone(code)
        self.assertTrue(output.endswith(STOPPED), output)
        self.assertTrue(gone(self.token))

    def test_many_files_in_one_folder_stop_the_build(self):
        code, output = self.build(maker(self.token, ["/dev/shm"], 250))
        self.assertIsNone(code)
        self.assertTrue(output.endswith(STOPPED), output)

    def test_a_build_under_the_limit_finishes(self):
        # At most 4 x 30 = 120 files, and 5 more in the work folder, which do not count.
        self.assertEqual(self.build(maker(self.token, self.folders, 30)), (0, "done\n"))

    def test_without_the_folders_nothing_is_counted(self):
        self.assertEqual(self.build(maker(self.token, self.folders, 60), folders=()), (0, "done\n"))

    def test_the_count_agrees_with_walking_the_folders(self):
        # Read another way: every entry in each folder's own file system,
        # walked through the root of one of the sandbox's processes without
        # going into folders mounted on it (such as the work folder, whose
        # mount point is a folder in /tmp).
        ready = self.work / "ready"
        code = maker(self.token, self.folders, 7, ready).replace("time.sleep(3)", "time.sleep(30)")
        process = subprocess.Popen(self.command(code), stdout=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        _, _, pids = tree_look(process.pid)
        counted = folder_files(pids, self.sandbox.memory_folders())
        inside = next(pid for pid in sorted(pids) if pid != process.pid)
        walked = 0
        for folder in self.sandbox.memory_folders():
            top = Path(f"/proc/{inside}/root") / folder.relative_to("/")
            device = top.stat().st_dev
            waiting = [top]
            while waiting:
                for entry in os.scandir(waiting.pop()):
                    walked += 1
                    found = entry.stat(follow_symlinks=False)
                    if entry.is_dir(follow_symlinks=False) and found.st_dev == device:
                        waiting.append(Path(entry.path))
        self.assertGreaterEqual(walked, len(self.folders) * 7)
        self.assertEqual(counted, walked)


class MemoryFoldersTest(unittest.TestCase):
    def test_home_each_scratch_folder_that_exists_and_dev_shm(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "home").mkdir()
            (root / "tmp").mkdir()
            sandbox = Bubblewrap(
                "bwrap", home=root / "home", scratch=(root / "tmp", root / "missing")
            )
            self.assertEqual(
                sandbox.memory_folders(), (root / "home", root / "tmp", Path("/dev/shm"))
            )

    def test_a_home_that_is_also_a_scratch_folder_is_named_once(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            sandbox = Bubblewrap("bwrap", home=root, scratch=(root,))
            self.assertEqual(sandbox.memory_folders(), (root, Path("/dev/shm")))


class BuildProjectTest(unittest.TestCase):
    def folders_given(self, sandbox) -> tuple:
        seen = {}

        def record(*args):
            seen["folders"] = args[8]
            return 0, ""

        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(gate, "_build", side_effect=record),
            mock.patch.object(gate, "dbt_installed", return_value=True),
        ):
            gate.build_project(Path(folder), Path(folder), Path(folder) / "w", sandbox=sandbox)
        return seen["folders"]

    def test_an_unisolated_build_has_no_folders_to_count(self):
        self.assertEqual(self.folders_given(Unisolated()), ())

    def test_a_sandboxed_build_has_its_sandboxs_folders(self):
        with tempfile.TemporaryDirectory() as home:
            sandbox = Bubblewrap("bwrap", home=Path(home))
            self.assertEqual(self.folders_given(sandbox), sandbox.memory_folders())


if __name__ == "__main__":
    unittest.main()

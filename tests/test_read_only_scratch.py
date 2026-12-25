"""In-memory folders made read-only for a command that writes only to its workspace."""

import json
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from test_gate_sandbox import needs_sandbox

from tenx.sandbox import Bubblewrap, Mounts, default_sandbox, python_folders


def remounted(arguments: list[str]) -> list[str]:
    return [arguments[i + 1] for i, flag in enumerate(arguments) if flag == "--remount-ro"]


class ArgumentsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home, self.tmp, self.var_tmp, self.work = (
            self.root / name for name in ("home", "tmp", "var-tmp", "work")
        )
        for folder in (self.home, self.tmp, self.var_tmp, self.work):
            folder.mkdir()
        self.box = Bubblewrap("bwrap", home=self.home, scratch=(self.tmp, self.var_tmp))

    def arguments(self, scratch: bool) -> list[str]:
        mounts = Mounts(workspace=self.work, network=False, scratch=scratch)
        return self.box.command(["true"], mounts)

    def test_scratch_is_on_by_default(self):
        self.assertTrue(Mounts(workspace=self.work).scratch)

    def test_off_remounts_exactly_the_writable_in_memory_folders(self):
        before = remounted(self.arguments(True))
        added = [path for path in remounted(self.arguments(False)) if path not in before]
        expected = {str(self.home), str(self.tmp), str(self.var_tmp), "/dev/shm"}
        self.assertEqual(set(added), expected)
        self.assertEqual(len(added), 4)

    def test_on_leaves_them_writable(self):
        found = remounted(self.arguments(True))
        for folder in (self.home, self.tmp, self.var_tmp):
            self.assertNotIn(str(folder), found)
        self.assertNotIn("/dev/shm", found)

    def test_every_remount_comes_after_the_workspace_is_bound(self):
        arguments = self.arguments(False)
        bound = arguments.index("--bind")
        self.assertEqual(arguments[bound + 1], str(self.work))
        first = arguments.index("--remount-ro")
        self.assertGreater(first, bound)
        self.assertGreater(first, arguments.index("/dev/shm"))

    def test_a_scratch_folder_that_does_not_exist_is_not_remounted(self):
        box = replace(self.box, scratch=(self.tmp, self.root / "missing"))
        mounts = Mounts(workspace=self.work, network=False, scratch=False)
        self.assertNotIn(str(self.root / "missing"), box.command(["true"], mounts))


# Tries to write to each folder named and writes what happened to the first argument.
PROBE = """
import errno, json, os, sys

found = {}
for folder in sys.argv[2:]:
    try:
        with open(os.path.join(folder, "probe"), "wb") as out:
            out.write(bytes(1024 * 1024))
        found[folder] = "written"
    except OSError as error:
        found[folder] = errno.errorcode[error.errno]
with open(sys.argv[1], "w") as report:
    json.dump(found, report)
"""


@needs_sandbox
class RealSandboxTest(unittest.TestCase):
    """The real sandbox, with whichever bubblewrap is found, setuid or not."""

    def run_probe(self, scratch: bool) -> dict:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name).resolve()
        box = default_sandbox()
        folders = [str(path) for path in box.memory_folders()]
        self.assertEqual(len(folders), len(set(folders)))
        command = [sys.executable, "-I", "-c", PROBE, str(work / "found.json"), *folders]
        mounts = Mounts(workspace=work, read_only=python_folders(), network=False, scratch=scratch)
        subprocess.run(box.command(command, mounts), check=True, timeout=60)
        found = json.loads((work / "found.json").read_text(encoding="utf-8"))
        self.assertIn("/dev/shm", found)
        self.assertIn(str(Path("/tmp").resolve()), found)
        return found

    def test_off_nothing_can_be_written_to_them(self):
        for folder, result in self.run_probe(False).items():
            self.assertEqual(result, "EROFS", folder)

    def test_on_each_can_be_written(self):
        for folder, result in self.run_probe(True).items():
            self.assertEqual(result, "written", folder)


if __name__ == "__main__":
    unittest.main()

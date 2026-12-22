"""Scratch folders that are links, in the real sandbox.

The links stand for a computer's /var/tmp; they are made in a folder of the
test's own, outside the sandbox's home folder, so nothing empties them
before bubblewrap reaches them. Each test runs on this machine's own
bubblewrap with the options the runner would give it.
"""

import os
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

from tenx.processes import folder_files, tree_look
from tenx.sandbox import Bubblewrap, Mounts, SandboxError, check, default_sandbox

FILES = 50


def bubblewrap() -> Bubblewrap:
    try:
        found = default_sandbox()
    except SandboxError:
        if os.environ.get("TENX_REQUIRE_SANDBOX"):
            raise
        raise unittest.SkipTest("bubblewrap is not available here") from None
    return found


class ScratchLinkRealTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.target = self.root / "real-var-tmp"
        self.tmp = self.root / "tmp"
        self.work = self.root / "work"
        for folder in (self.root / "home", self.target, self.tmp, self.work):
            folder.mkdir()
        (self.target / "computers-file").write_text("kept\n", encoding="utf-8")

    def sandbox(self, *scratch: Path) -> Bubblewrap:
        return replace(
            bubblewrap(), home=self.root / "home", scratch=scratch, covered=(), sockets=()
        )

    def run_in(self, sandbox: Bubblewrap, script: str) -> str:
        command = sandbox.command(["sh", "-c", script], Mounts(workspace=self.work))
        finished = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(finished.returncode, 0, finished.stderr)
        return finished.stdout

    def check_link(self, value: str) -> None:
        link = self.root / "var-tmp"
        os.symlink(value, link)
        sandbox = self.sandbox(link)
        check(sandbox)
        seen = self.run_in(sandbox, f"ls -A {link}; echo made > {link}/new && echo wrote")
        self.assertEqual(seen, "wrote\n")
        self.assertEqual(sorted(os.listdir(self.target)), ["computers-file"])

    def test_an_absolute_link_is_an_empty_folder_kept_apart(self):
        self.check_link(str(self.target))

    def test_a_relative_link_is_an_empty_folder_kept_apart(self):
        self.check_link("real-var-tmp")

    def test_a_link_to_a_folder_already_emptied_is_that_folder(self):
        link = self.root / "var-tmp"
        os.symlink(str(self.tmp), link)
        seen = self.run_in(
            self.sandbox(self.tmp, link), f"echo made > {link}/new && cat {self.tmp}/new"
        )
        self.assertEqual(seen, "made\n")
        self.assertEqual(os.listdir(self.tmp), [])

    def test_the_look_counts_files_made_through_an_absolute_link(self):
        link = self.root / "var-tmp"
        os.symlink(str(self.target), link)
        sandbox = self.sandbox(self.tmp, link)
        ready = self.work / "ready"
        script = f"for n in $(seq {FILES}); do : > {link}/f$n; done; : > {ready}; exec sleep 30"
        command = sandbox.command(["sh", "-c", script], Mounts(workspace=self.work))
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(ready.exists())
        _, _, pids = tree_look(process.pid)
        # The home folder and /dev/shm are empty; /tmp holds nothing either.
        self.assertEqual(folder_files(pids, sandbox.memory_folders()), FILES)


if __name__ == "__main__":
    unittest.main()

"""Tests for the look at a sandbox's in-memory folders while it is being set up.

For its first moments bubblewrap's process is in the sandbox's mount
namespace with the computer's own root, so /tmp and the home folder read
through it are the computer's. The look must not take what they hold for
what the agent or build wrote. Here a process is kept in that state on
purpose: bubblewrap showing the computer's folders as they are, which
needs no more of the machine than the sandbox itself.

The tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from test_gate_memory import needs_sandbox

from tenx.engineer import AgentLimits, run_agent
from tenx.gate import _build
from tenx.processes import folder_bytes, folder_files, tree_look
from tenx.sandbox import Mounts, default_sandbox, python_folders

MIB = 2**20
GIB = 2**30
# Far fewer files, and far less, than any computer's own folders hold.
FILES = 50
SIZE = MIB
# Longer than two looks.
HELD = 1.5
REPORT = '{"subtype": "success"}'


class HeldInSetup:
    """A sandbox whose process has the computer's own root for as long as it runs."""

    def __init__(self, sandbox):
        self.executable = sandbox.executable

    def command(self, command: list[str], mounts: Mounts | None = None) -> list[str]:
        return [self.executable, "--dev-bind", "/", "/", "--die-with-parent", *command]


@needs_sandbox
class SetupLookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.work, home = root / "work", root / "home"
        self.work.mkdir()
        home.mkdir()
        self.sandbox = replace(default_sandbox(), home=home, memory_folder_size=None)
        self.folders = self.sandbox.memory_folders()
        # The computer's own folders are past both figures, so a look that
        # counted them would stop what is run below.
        disk = os.statvfs(home)
        self.assertGreater((disk.f_blocks - disk.f_bfree) * disk.f_frsize, SIZE)

    def inside(self, command: list[str]) -> set[int]:
        """The processes of ``command`` once one is in another mount namespace."""
        process = subprocess.Popen(command)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        own = os.readlink("/proc/self/ns/mnt")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            _, _, pids = tree_look(process.pid)
            for pid in pids:
                try:
                    if os.readlink(f"/proc/{pid}/ns/mnt") != own:
                        return pids
                except OSError:
                    continue
            time.sleep(0.02)
        self.fail("no process reached another mount namespace")

    def test_the_computers_own_folders_are_not_counted(self):
        pids = self.inside(HeldInSetup(self.sandbox).command(["sleep", "30"]))
        self.assertEqual(folder_files(pids, self.folders), 0)
        self.assertEqual(folder_bytes(pids, self.folders), 0)

    def test_a_build_is_not_stopped_for_them(self):
        command = HeldInSetup(self.sandbox).command(["sleep", str(HELD)])
        with mock.patch("tenx.gate.MEMORY_FOLDER_ENTRIES", FILES):
            code, output = _build(
                command,
                self.work,
                dict(os.environ),
                60,
                tasks=1024,
                memory_folders=self.folders,
                folder_size=SIZE,
            )
        self.assertEqual((code, output), (0, ""))

    def agent(self, held: float, code: str):
        """``code`` as an agent whose sandbox takes ``held`` seconds longer to set up."""
        first = HeldInSetup(self.sandbox).command(["sleep", str(held)])
        slow = self.work / "slow-bwrap"
        slow.write_text(
            f'#!/bin/sh\n{" ".join(first)}\nexec {self.sandbox.executable} "$@"\n',
            encoding="utf-8",
        )
        slow.chmod(0o755)
        with (
            mock.patch("tenx.gate.MEMORY_FOLDER_ENTRIES", FILES),
            mock.patch("tenx.sandbox.memory_folder_size", return_value=SIZE),
        ):
            return run_agent(
                self.work,
                [sys.executable, "-c", code],
                self.work / "agent.json",
                60,
                replace(self.sandbox, executable=str(slow)),
                Mounts(workspace=self.work, read_only=python_folders()),
                AgentLimits(4 * GIB, 1024),
            )

    def test_an_agent_is_not_stopped_for_them(self):
        agent = self.agent(HELD, f"print({REPORT!r})")
        self.assertEqual((agent.stopped, agent.report), ("", {"subtype": "success"}))

    def test_an_agent_is_still_held_to_its_own_after_a_slow_set_up(self):
        makes = f"import time\nfor n in range({2 * FILES}): open(f'/tmp/{{n}}', 'w').close()\n"
        agent = self.agent(HELD, makes + "time.sleep(30)")
        self.assertEqual(
            agent.stopped, f"it made more than {FILES} files in its temporary folders in memory"
        )


if __name__ == "__main__":
    unittest.main()

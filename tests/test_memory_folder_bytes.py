"""Tests for holding a sandbox's unsized in-memory folders to their size by the look.

Where bubblewrap cannot size the folders it makes in memory (before 0.7.0,
or installed setuid), the gate and the runner read how much each holds
every half second and stop the tree once one holds more than a sized
folder would. Here the folders are left unsized on purpose, so the tests
run on any bubblewrap; with a setuid one they are unsized anyway.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock

from test_gate_memory import DECLARATION, PROJECT, needs_sandbox
from test_gate_timeout import PROMPTLY, gone, running

from demo.generate import generate
from tenx.engineer import AgentLimits, run_agent
from tenx.gate import FAIL, _build, build_project, check_build, load_declaration
from tenx.processes import folder_bytes, tree_look
from tenx.sandbox import Mounts, default_sandbox, python_folders

MIB = 2**20
GIB = 2**30
SIZE = 8 * MIB
REASON = "it wrote more than 8 MiB to a temporary folder in memory"


def writer(
    token: str, sizes: dict[str, int], ready: Path | None = None, wait: float = 3, end: str = "done"
) -> str:
    """Python code that writes ``sizes[folder]`` MiB into each folder, then waits.

    It writes ``ready`` once done and prints ``end`` if not stopped.
    """
    return f"""\
import os, time  # {token}
for folder, mib in {sizes!r}.items():
    with open(os.path.join(folder, "filler"), "wb") as out:
        for _ in range(mib):
            out.write(b"x" * {MIB})
if {str(ready)!r} != "None":
    open({str(ready)!r}, "w").close()
time.sleep({wait})
print({end!r})
"""


class Sandboxed(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.work, self.home = self.root / "work", self.root / "home"
        self.work.mkdir()
        self.home.mkdir()
        # Unsized, as a setuid bubblewrap or one before 0.7.0 leaves them.
        self.sandbox = replace(default_sandbox(), home=self.home, memory_folder_size=None)
        self.token = f"tenx-test-{uuid.uuid4().hex}"
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        for pid in running(self.token):
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass


@needs_sandbox
class BuildTest(Sandboxed):
    def build(self, sizes: dict[str, int], folder_size: int | None = SIZE):
        command = self.sandbox.command(
            [sys.executable, "-c", writer(self.token, sizes)],
            Mounts(workspace=self.work, network=False),
        )
        started = time.monotonic()
        result = _build(
            command,
            self.work,
            dict(os.environ),
            120,
            tasks=1024,
            memory_folders=self.sandbox.memory_folders(),
            folder_size=folder_size,
        )
        self.assertLess(time.monotonic() - started, PROMPTLY)
        return result

    def test_a_folder_past_its_size_stops_the_build(self):
        code, output = self.build({"/tmp": 16})
        self.assertIsNone(code)
        self.assertTrue(output.endswith(f"the gate stopped the build: {REASON}\n"), output)
        self.assertTrue(gone(self.token))

    def test_each_folder_is_held_on_its_own(self):
        self.assertIsNone(self.build({str(self.home): 16})[0])
        self.assertIsNone(self.build({"/dev/shm": 16})[0])

    def test_folders_each_under_their_size_finish_whatever_they_hold_together(self):
        sizes = {"/tmp": 6, "/var/tmp": 6, "/dev/shm": 6, str(self.home): 6}
        self.assertEqual(self.build(sizes), (0, "done\n"))

    def test_without_a_size_the_folders_are_not_held(self):
        self.assertEqual(self.build({"/tmp": 16}, folder_size=None), (0, "done\n"))

    def test_the_figure_agrees_with_the_files_written(self):
        # Read another way: the blocks of every file on /tmp's own file
        # system, walked through the root of a process in the sandbox.
        ready = self.work / "ready"
        code = writer(self.token, {"/tmp": 5}, ready, wait=30)
        command = self.sandbox.command(
            [sys.executable, "-c", code], Mounts(workspace=self.work, network=False)
        )
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        _, _, pids = tree_look(process.pid)
        read = folder_bytes(pids, (Path("/tmp"),))
        inside = next(pid for pid in sorted(pids) if pid != process.pid)
        top = Path(f"/proc/{inside}/root/tmp")
        device, walked = top.stat().st_dev, 0
        for folder, folders, files in os.walk(top):
            folders[:] = [f for f in folders if os.lstat(Path(folder, f)).st_dev == device]
            walked += sum(os.lstat(Path(folder, f)).st_blocks * 512 for f in files)
        self.assertEqual(walked, 5 * MIB)
        self.assertAlmostEqual(read, walked, delta=64 * 1024)


@needs_sandbox
class RealBuildTest(Sandboxed):
    """The gate's own build of a project whose Python model fills /tmp."""

    def test_the_gate_stops_the_build_and_says_why(self):
        raw = self.root / "raw"
        generate(7, 20, raw, self.root / "answers")
        project = self.root / "project"
        shutil.copytree(PROJECT, project)
        (project / "models" / "filler.py").write_text(
            "def model(dbt, session):\n"
            "    import time\n"
            f"    exec({writer(self.token, {'/tmp': 16}, wait=60)!r})\n"
            "    return session.sql('select 1 as one').df()\n",
            encoding="utf-8",
        )
        with mock.patch("tenx.sandbox.memory_folder_size", return_value=SIZE):
            code, run_results, output = build_project(
                project, raw, self.root / "build", sandbox=self.sandbox, timeout=300
            )
        results, _ = check_build(code, run_results, load_declaration(DECLARATION), output)
        self.assertIsNone(code)
        self.assertEqual((results[0].subject, results[0].status), ("project", FAIL))
        self.assertEqual(
            results[0].detail.splitlines()[-1], f"the gate stopped the build: {REASON}"
        )
        self.assertTrue(gone(self.token))


@needs_sandbox
class AgentTest(Sandboxed):
    def test_an_agent_past_the_size_is_stopped(self):
        code = writer(self.token, {"/tmp": 16}, wait=60)
        with mock.patch("tenx.sandbox.memory_folder_size", return_value=SIZE):
            agent = run_agent(
                self.work,
                [sys.executable, "-c", code],
                self.work / "agent.json",
                60,
                self.sandbox,
                Mounts(workspace=self.work, read_only=python_folders()),
                AgentLimits(4 * GIB, 1024),
            )
        self.assertEqual(agent.stopped, REASON)
        self.assertTrue(gone(self.token))

    def test_an_agent_within_it_finishes(self):
        code = writer(self.token, {"/tmp": 4}, wait=1, end='{"subtype": "success"}')
        with mock.patch("tenx.sandbox.memory_folder_size", return_value=SIZE):
            agent = run_agent(
                self.work,
                [sys.executable, "-c", code],
                self.work / "agent.json",
                60,
                self.sandbox,
                Mounts(workspace=self.work, read_only=python_folders()),
                AgentLimits(4 * GIB, 1024),
            )
        self.assertEqual((agent.stopped, agent.report["subtype"]), ("", "success"))


if __name__ == "__main__":
    unittest.main()

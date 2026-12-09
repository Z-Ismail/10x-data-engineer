"""Tests for how much an agent may write to disk.

No file an agent writes can grow past its disk limit, but it could write
many files under it. While an agent runs, the runner looks at how much the
folders it writes to (its workspace and, in a sandbox, its private Claude
Code folder) have grown since it started, and stops it, with everything it
started, once that passes the limit or a folder holds more than the gate's
number of files.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from test_agent_limits import reporting
from test_build_disk_watch import PAST, writer
from test_gate_memory import needs_sandbox
from test_gate_timeout import gone, running

from tenx import engineer, gate
from tenx.engineer import AgentLimits, run_agent
from tenx.gate import GIB
from tenx.sandbox import Mounts, Unisolated, default_sandbox, python_folders

MIB = 2**20
DISK = 8 * MIB
STOPPED = "it wrote more than 8 MiB to its folders"


def quiet(code: str) -> str:
    """``code`` with its progress line sent to stderr, so its report stays valid JSON."""
    return code.replace("print('wrote', n + 1)", "print('wrote', n + 1, file=sys.stderr)").replace(
        "import os, time", "import os, sys, time"
    )


class DiskWatchTest(unittest.TestCase):
    """An unisolated agent is stopped once its workspace grows past the limit."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.report = self.root / "agent.json"
        self.token = f"tenx-test-{uuid.uuid4().hex}"
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        for pid in running(self.token):
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

    def agent(self, code: str, disk: int = DISK, timeout: float = 60):
        started = time.monotonic()
        agent = run_agent(
            self.workspace,
            [sys.executable, "-c", reporting(quiet(code))],
            self.report,
            timeout,
            Unisolated(),
            limits=AgentLimits(4 * GIB, 1000, disk),
        )
        return agent, time.monotonic() - started

    def assert_stopped(self, agent, took, reason=STOPPED):
        self.assertEqual(agent.stopped, reason)
        self.assertEqual(agent.missing, "stopped")
        self.assertIsNone(agent.report)
        self.assertFalse(self.report.exists())
        self.assertLess(took, 30)
        self.assertTrue(gone(self.token))

    def test_many_files_past_the_limit_are_stopped(self):
        agent, took = self.agent(writer(self.token, **PAST))
        self.assert_stopped(agent, took)
        self.assertEqual(agent.describe(), f"stopped: {STOPPED}")

    def test_an_agent_within_the_limit_reports_as_before(self):
        agent, _ = self.agent(writer(self.token, files=8, wait=1.5))
        self.assertEqual(agent.stopped, "")
        self.assertEqual(agent.report, {"subtype": "success", "num_turns": 1})

    def test_what_the_workspace_held_before_does_not_count(self):
        (self.workspace / "old.bin").write_bytes(os.urandom(3 * DISK))
        agent, _ = self.agent(writer(self.token, files=8, wait=1.5))
        self.assertEqual(agent.stopped, "")
        self.assertEqual(agent.report["subtype"], "success")

    def test_too_many_files_are_stopped(self):
        code = (
            "import pathlib, time  # " + self.token + "\n"
            "for n in range(80):\n"
            "    pathlib.Path(f'f{n}').touch()\n"
            "time.sleep(60)\n"
        )
        with mock.patch.object(gate, "WORK_FOLDER_ENTRIES", 50):
            agent, took = self.agent(code)
        self.assert_stopped(agent, took, "it made more than 50 files in its folders")

    def test_the_workspace_is_looked_at_while_the_agent_runs(self):
        looks = []

        def look(places, before, disk, place):
            looks.append((places, disk, place))

        with mock.patch.object(engineer, "over_disk", side_effect=look):
            agent, _ = self.agent("import time; time.sleep(1.6)")
        self.assertEqual(agent.report["subtype"], "success")
        self.assertGreaterEqual(len(looks), 2)
        self.assertEqual(set(looks), {((self.workspace, self.workspace), DISK, "its folders")})


@needs_sandbox
class SandboxedDiskWatchTest(DiskWatchTest):
    """In the real sandbox the private Claude Code folder counts too."""

    def agent(self, code: str, disk: int = DISK, timeout: float = 60):
        started = time.monotonic()
        with mock.patch.object(engineer, "claude_sign_in", return_value=None):
            agent = run_agent(
                self.workspace,
                [sys.executable, "-c", reporting(quiet(code))],
                self.report,
                timeout,
                default_sandbox(),
                Mounts(workspace=self.workspace, read_only=python_folders()),
                AgentLimits(4 * GIB, 1000, disk),
            )
        return agent, time.monotonic() - started

    def test_the_workspace_is_looked_at_while_the_agent_runs(self):
        looks = []

        def look(places, before, disk, place):
            looks.append(places)

        with mock.patch.object(engineer, "over_disk", side_effect=look):
            agent, _ = self.agent("import time; time.sleep(1.6)")
        self.assertEqual(agent.report["subtype"], "success")
        self.assertGreaterEqual(len(looks), 2)
        workspace, again, config = looks[0]
        self.assertEqual((workspace, again), (self.workspace, self.workspace))
        self.assertTrue(config.name.startswith("tenx-claude-"))

    def test_writes_to_the_private_claude_code_folder_count(self):
        code = (
            "import os, time  # " + self.token + "\n"
            "folder = os.environ['CLAUDE_CONFIG_DIR']\n"
            "for n in range(64):\n"
            "    with open(os.path.join(folder, f'part{n}.bin'), 'wb') as out:\n"
            "        out.write(os.urandom(256 * 1024))\n"
            "time.sleep(600)\n"
        )
        agent, took = self.agent(code)
        self.assert_stopped(agent, took)
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_a_program_with_the_signal_at_its_default_is_ended_at_the_cap(self):
        # Claude Code's shell starts commands with the signal sent at the
        # file size limit back at its default, as Python's subprocess does,
        # which ends the writer; the file still stops at the limit.
        code = (
            "import json, os, subprocess\n"
            "done = subprocess.run(['dd', 'if=/dev/zero', 'of=big.bin', 'bs=1M', 'count=3'],"
            " capture_output=True)\n"
            "print(json.dumps({'subtype': 'success', 'code': done.returncode,"
            " 'size': os.path.getsize('big.bin')}))\n"
        )
        with mock.patch.object(engineer, "claude_sign_in", return_value=None):
            agent = run_agent(
                self.workspace,
                [sys.executable, "-c", code],
                self.report,
                60,
                default_sandbox(),
                Mounts(workspace=self.workspace, read_only=python_folders()),
                AgentLimits(4 * GIB, 1000, MIB),
            )
        self.assertEqual((agent.report["code"], agent.report["size"]), (-25, MIB))


if __name__ == "__main__":
    unittest.main()

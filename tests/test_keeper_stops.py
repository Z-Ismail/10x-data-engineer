"""Tests for the runner's stops on unisolated runs that left a process behind.

An agent, a gate build or the contract's counting run unisolated through
the keeper. When the runner stops one (its time or another limit) it kills
the group, which holds the keeper; a process that left the group would be
handed outside the tree as the keeper died. So the runner kills the whole
tree first. Each command here leaves such a process and ignores SIGTERM,
so the keeper alone cannot end it before the group is killed; the
processes carry a token on their command line so the tests can look for
them afterwards.
"""

import os
import signal
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tenx import engineer
from tenx.contract import ContractError
from tenx.counting import _run as count
from tenx.engineer import AgentLimits, run_agent
from tenx.gate import _build
from tenx.sandbox import Unisolated

MIB = 2**20
GIB = 2**30
LINUX = sys.platform.startswith("linux")
# Leaves argv[2] processes that left their session, each holding argv[3]
# MiB, then starts argv[4] threads, ignores SIGTERM and waits.
LEAVES = """\
import os, signal, sys, threading, time
token, count, size, threads = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
for _ in range(count):
    if os.fork() == 0:
        os.setsid()
        if os.fork() == 0:
            os.execvp(sys.executable, [sys.executable, "-c",
                f"import time; held = bytearray({size} * 2**20); time.sleep(600)", token])
        os._exit(0)
    os.wait()
signal.signal(signal.SIGTERM, signal.SIG_IGN)
for _ in range(threads):
    threading.Thread(target=time.sleep, args=(600,), daemon=True).start()
time.sleep(600)
"""


def running(token: str) -> list[int]:
    """Process ids whose command line holds token, other than this one's."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            command = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if token.encode() in command:
            found.append(int(entry.name))
    return found


def gone(token: str, within: float = 5.0) -> bool:
    deadline = time.monotonic() + within
    while running(token):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def kill(token: str) -> None:
    for pid in running(token):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@unittest.skipUnless(LINUX, "the keeper is used on Linux only")
class StopsTest(unittest.TestCase):
    def setUp(self):
        self.token = f"tenx-stops-{uuid.uuid4().hex}"
        self.addCleanup(kill, self.token)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()

    def leaves(self, count=1, size=1, threads=0) -> list[str]:
        return [sys.executable, "-c", LEAVES, self.token, str(count), str(size), str(threads)]

    def agent(self, timeout, limits) -> engineer.AgentRun:
        with mock.patch.object(engineer, "STOP_GRACE_SECONDS", 1):
            return run_agent(
                self.folder,
                self.leaves(threads=40),
                self.folder / "agent.json",
                timeout,
                Unisolated(),
                limits=limits,
            )

    def test_an_agent_stopped_at_its_time_limit(self):
        agent = self.agent(3, AgentLimits(4 * GIB, 1024, GIB))
        self.assertEqual(agent.timed_out_after, 3)
        self.assertTrue(gone(self.token), "the agent left a process running")

    def test_an_agent_stopped_at_a_limit(self):
        agent = self.agent(60, AgentLimits(4 * GIB, 20, GIB))
        self.assertIn("processes and threads", agent.stopped)
        self.assertTrue(gone(self.token), "the agent left a process running")

    def test_a_build_stopped_at_its_time_limit(self):
        code, output = _build(Unisolated().command(self.leaves(), None), self.folder, {}, 3)
        self.assertIsNone(code)
        self.assertIn("after 3 seconds", output)
        self.assertTrue(gone(self.token), "the build left a process running")

    def test_a_build_whose_left_processes_hold_too_much_together(self):
        # Two processes of 120 MiB that left the build, each under 200 MiB,
        # together over it: counted only because they stay in the tree.
        command = Unisolated().command(self.leaves(count=2, size=120), None)
        code, output = _build(command, self.folder, {}, 60, memory=200 * MIB)
        self.assertIsNone(code)
        self.assertIn("held more than 200 MiB", output)
        self.assertTrue(gone(self.token), "the build left a process running")

    def test_a_count_stopped_at_its_time_limit(self):
        # A process left running would hold the count's output open, and
        # the runner would wait for it: the count is given 30 s to return.
        raised = []

        def counting():
            try:
                count(Unisolated().command(self.leaves(), None), "", self.folder, 3, {})
            except ContractError as error:
                raised.append(error)

        thread = threading.Thread(target=counting, daemon=True)
        thread.start()
        thread.join(30)
        alive = thread.is_alive()
        kill(self.token)
        thread.join(30)
        self.assertFalse(alive, "the count waited for a process it left running")
        self.assertEqual(len(raised), 1)
        self.assertTrue(gone(self.token), "the count left a process running")

    def test_without_the_keeper_the_build_misses_what_left_it(self):
        # The control: the same build as given leaves both processes running
        # and is stopped only at its time limit.
        code, output = _build(self.leaves(count=2, size=120), self.folder, {}, 3, memory=200 * MIB)
        self.assertIsNone(code)
        self.assertIn("after 3 seconds", output)
        time.sleep(0.5)
        self.assertEqual(len(running(self.token)), 2)


if __name__ == "__main__":
    unittest.main()

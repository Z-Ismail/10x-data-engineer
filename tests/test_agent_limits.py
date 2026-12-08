"""Tests for the limits an agent session starts under.

Every agent starts through the gate's memory limiter, outside any sandbox,
so it and everything it starts are each held to the memory limit; a
sandboxed agent also starts through the task limiter inside the sandbox,
where the limit counts only the agent's own processes. The stand-in agent
here prints, as its report, the limits it finds itself under.
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from test_build_memory_watch import forker
from test_build_task_watch import starter
from test_gate_timeout import gone, running

from tenx import engineer
from tenx.engineer import AgentLimits, run_agent
from tenx.gate import MEMORY_LIMITER, SANDBOX_OWN_TASKS, TASK_LIMITER, build_memory, build_tasks
from tenx.sandbox import Unisolated

MIB = 2**20

GIB = 2**30
PYTHON = os.path.normpath(os.path.abspath(sys.executable))
# Reports the memory limit it runs under, as Claude Code reports its result.
REPORTS_LIMITS = (
    "import json, resource; "
    "print(json.dumps({'subtype': 'success', "
    "'data': resource.getrlimit(resource.RLIMIT_DATA)}))"
)


class PassThrough:
    """A sandbox that starts the command as it is, through env, and keeps no config folder."""

    isolated = False

    def command(self, command, mounts):
        return ["env", *command]


class LimitsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def run_stand_in(self, sandbox, limits=None):
        started = []
        real = subprocess.Popen

        def spy(command, *args, **kwargs):
            started.append(list(command))
            return real(command, *args, **kwargs)

        with mock.patch.object(engineer.subprocess, "Popen", side_effect=spy):
            agent = run_agent(
                self.root,
                [sys.executable, "-c", REPORTS_LIMITS],
                self.root / "agent.json",
                60,
                sandbox,
                limits=limits,
            )
        self.assertEqual(len(started), 1)
        return agent, started[0]

    def test_the_default_limits_are_a_gate_builds(self):
        self.assertEqual(AgentLimits.default(), AgentLimits(build_memory(), build_tasks()))

    def test_an_unisolated_agent_runs_under_the_memory_limit_only(self):
        agent, command = self.run_stand_in(Unisolated(), AgentLimits(3 * GIB, 100))
        self.assertEqual(agent.report["data"], [3 * GIB, 3 * GIB])
        self.assertEqual(
            command[:7], [PYTHON, "-I", "-c", MEMORY_LIMITER, str(3 * GIB), "-", sys.executable]
        )
        self.assertNotIn(TASK_LIMITER, command)

    def test_a_sandboxed_agent_gets_the_task_limit_inside_the_sandbox(self):
        agent, command = self.run_stand_in(PassThrough(), AgentLimits(5 * GIB, 300))
        self.assertEqual(agent.report["data"], [5 * GIB, 5 * GIB])
        # Memory outside, so the sandbox itself inherits it; tasks inside.
        self.assertEqual(command[:6], [PYTHON, "-I", "-c", MEMORY_LIMITER, str(5 * GIB), "-"])
        self.assertEqual(command[6], "env")
        self.assertEqual(
            command[7:12], [PYTHON, "-I", "-c", TASK_LIMITER, str(300 - SANDBOX_OWN_TASKS)]
        )
        self.assertEqual(command[12:], [sys.executable, "-c", REPORTS_LIMITS])

    def test_without_limits_the_agent_gets_the_default(self):
        with mock.patch.object(engineer, "build_memory", return_value=6 * GIB):
            agent, _ = self.run_stand_in(Unisolated())
        self.assertEqual(agent.report["data"], [6 * GIB, 6 * GIB])


def reporting(code: str) -> str:
    """``code``, then a report as Claude Code prints one, if it gets that far."""
    # The stand-ins' own "done" goes to stderr, so the report stays valid JSON.
    code = code.replace('print("done")', 'print("done", file=__import__("sys").stderr)')
    return code + '\nprint(\'{"subtype": "success", "num_turns": 1}\')\n'


class WatchTest(unittest.TestCase):
    """A running agent is stopped once its whole tree is over a limit."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.token = f"tenx-test-{uuid.uuid4().hex}"
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        for pid in running(self.token):
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

    def agent(self, code: str, limits: AgentLimits, timeout: float = 60):
        started = time.monotonic()
        agent = run_agent(
            self.root,
            [sys.executable, "-c", reporting(code)],
            self.root / "agent.json",
            timeout,
            Unisolated(),
            limits=limits,
        )
        return agent, time.monotonic() - started

    def assert_no_report_left(self):
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), [])

    def test_processes_holding_too_much_memory_together_are_stopped(self):
        # Four children of 80 MiB, each under the 200 MiB limit on a process.
        code = forker(self.token, children=4, child=80, wait=60)
        agent, took = self.agent(code, AgentLimits(200 * MIB, 1000))
        self.assertEqual(agent.stopped, "its processes held more than 200 MiB of memory together")
        self.assertIsNone(agent.report)
        self.assertEqual(agent.missing, "stopped")
        self.assertLess(took, 30)
        self.assertTrue(gone(self.token))
        self.assert_no_report_left()

    def test_too_many_processes_and_threads_are_stopped(self):
        code = starter(self.token, processes=10, threads=40)
        agent, took = self.agent(code, AgentLimits(4 * 2**30, 40))
        self.assertEqual(agent.stopped, "it ran more than 40 processes and threads at once")
        self.assertEqual(agent.describe(), f"stopped: {agent.stopped}")
        self.assertLess(took, 30)
        self.assertTrue(gone(self.token))
        self.assert_no_report_left()

    def test_an_agent_within_its_limits_reports_as_before(self):
        code = forker(self.token, children=2, child=20, wait=1.5)
        agent, _ = self.agent(code, AgentLimits(200 * MIB, 40))
        self.assertEqual(agent.stopped, "")
        self.assertEqual(agent.report, {"subtype": "success", "num_turns": 1})
        self.assertEqual(agent.describe(), "success after 1 turns (exit 0)")
        self.assertTrue((self.root / "agent.json").is_file())

    def test_an_agent_past_its_time_is_still_timed_out(self):
        agent, took = self.agent(
            f"import time; time.sleep(60)  # {self.token}", AgentLimits(GIB, 40), 1.2
        )
        self.assertEqual((agent.timed_out_after, agent.stopped), (1.2, ""))
        self.assertLess(took, 1.2 + engineer.STOP_GRACE_SECONDS)
        self.assertTrue(gone(self.token))

    def test_the_tree_is_looked_at_while_the_agent_runs(self):
        looks = []

        def look(root, memory, tasks, folders):
            looks.append((memory, tasks, folders))

        with mock.patch.object(engineer, "over_limits", side_effect=look):
            agent, _ = self.agent("import time; time.sleep(1.6)", AgentLimits(GIB, 77))
        self.assertEqual(agent.report["subtype"], "success")
        self.assertGreaterEqual(len(looks), 2)
        self.assertEqual(set(looks), {(GIB, 77, ())})


if __name__ == "__main__":
    unittest.main()

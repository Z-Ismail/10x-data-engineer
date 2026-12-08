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
import unittest
from pathlib import Path
from unittest import mock

from tenx import engineer
from tenx.engineer import AgentLimits, run_agent
from tenx.gate import MEMORY_LIMITER, SANDBOX_OWN_TASKS, TASK_LIMITER, build_memory, build_tasks
from tenx.sandbox import Unisolated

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


if __name__ == "__main__":
    unittest.main()

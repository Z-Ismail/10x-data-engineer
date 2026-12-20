"""Real agents and builds started by a comparison's runs, under their share.

Two runs at once each start a stand-in agent through the agent runner, or a
real dbt build of the reference project, with no limits given: each must
run under half of one build's limits (an agent's processes held to half
the memory together, each process reserving 4 GiB, as any agent's).

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_gate_memory import PROJECT, needs_sandbox
from test_scout_limits import STAND_IN

from demo.generate import generate
from tenx import engineer, gate
from tenx.compare import run_comparison
from tenx.gate import DUCKDB_SHARE, build_memory, build_project
from tenx.ports import Mounts
from tenx.sandbox import Unisolated, default_sandbox

MIB = 2**20
DECLARATION = Path(__file__).parent / "fixtures" / "demo_gate.json"
DEMO_GOAL = Path(__file__).resolve().parent.parent / "demo" / "goal.md"


class RealComparisonAgentsTest(unittest.TestCase):
    """Stand-in agents in two runs at once each run under half the limits."""

    sandbox = Unisolated

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.datasets = {}
        for name in ("a", "b"):
            (self.root / "data" / name).mkdir(parents=True)
            self.datasets[name] = self.root / "data" / name
        tools = tempfile.TemporaryDirectory()
        self.addCleanup(tools.cleanup)
        self.tools = Path(tools.name).resolve()
        self.claude = self.tools / "claude"
        # Waits a second, so that the two runs' agents run at the same time.
        self.claude.write_text(STAND_IN.format(python=sys.executable, write=0, wait=1))
        self.claude.chmod(0o755)
        self.whole = build_memory()

    def agent(self, raw, goal, checks, out, claude, scouts, cross_source):
        out.mkdir(parents=True)
        agent = engineer.run_agent(
            out,
            [str(self.claude)],
            out / "agent.json",
            60,
            self.sandbox(),
            Mounts(workspace=out, read_only=(self.tools,)),
        )
        self.assertEqual(agent.report and agent.report["subtype"], "success", agent)

    def test_each_agent_runs_under_half_the_limits(self):
        free = SimpleNamespace(free=96 * MIB)
        looked = []
        real_look = engineer.over_limits

        def look(root, memory, tasks, folders, folder_size):
            looked.append(memory)
            return real_look(root, memory, tasks, folders, folder_size)

        with (
            mock.patch.object(engineer, "claude_sign_in", return_value=None),
            mock.patch.object(gate.shutil, "disk_usage", return_value=free),
            mock.patch.object(engineer, "over_limits", side_effect=look),
        ):
            run_comparison(
                self.datasets,
                DEMO_GOAL,
                DECLARATION,
                self.root / "comparison",
                arms=("alone",),
                trials=1,
                parallel=2,
                runner=self.agent,
                progress=lambda line: None,
            )
        found = sorted((self.root / "comparison").rglob("limits.json"))
        self.assertEqual(len(found), 2)
        for path in found:
            limits = json.loads(path.read_text(encoding="utf-8"))
            with self.subTest(run=str(path.parent)):
                self.assertEqual(limits["RLIMIT_DATA"], [4 * 2**30] * 2)
                # Half of 96 MiB free is one build's disk; each run gets half of that.
                self.assertEqual(limits["RLIMIT_FSIZE"], [24 * MIB] * 2)
        # The agents each wait a second, so the runner looked at both.
        self.assertGreaterEqual(len(looked), 2)
        self.assertEqual(set(looked), {self.whole // 2})


@needs_sandbox
class SandboxedComparisonAgentsTest(RealComparisonAgentsTest):
    sandbox = staticmethod(default_sandbox)


@needs_sandbox
class RealComparisonBuildsTest(unittest.TestCase):
    """A real dbt build in each of two runs at once tells DuckDB a quarter of its half."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.raw = self.root / "data" / "a"
        generate(11, 20, self.raw, self.root / "answers")
        self.whole = build_memory()

    def build(self, raw, goal, checks, out, claude, scouts, cross_source):
        out.mkdir(parents=True)
        shutil.copytree(PROJECT, out / "project")
        code, _, output = build_project(
            out / "project", raw, out / "work", sandbox=default_sandbox()
        )
        self.assertEqual(code, 0, output)

    def test_each_build_is_held_to_half_the_memory(self):
        run_comparison(
            {"a": self.raw},
            DEMO_GOAL,
            DECLARATION,
            self.root / "comparison",
            arms=("alone", "cross-source"),
            trials=1,
            parallel=2,
            runner=self.build,
            progress=lambda line: None,
        )
        found = sorted((self.root / "comparison").rglob("profiles.yml"))
        self.assertEqual(len(found), 2)
        setting = f"memory_limit: '{self.whole // 2 // DUCKDB_SHARE // MIB}MiB'"
        for path in found:
            with self.subTest(run=str(path)):
                self.assertIn(setting, path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

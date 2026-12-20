"""Tests for the limits the scouts share.

Up to four scouts run at once, one per raw table. Together they may use
what one agent may: each is given an equal share of one agent's memory,
processes and disk, the disk read once before any starts. The memory share
is what a scout's processes may hold together; each process may reserve
4 GiB, as any agent's.

The sandboxed test is skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then it fails instead.
"""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from test_gate_memory import needs_sandbox
from test_gate_sandbox import own_user_namespace

from tenx import engineer
from tenx.engineer import AgentLimits, run_scouts
from tenx.gate import GIB, SANDBOX_OWN_TASKS
from tenx.ports import AgentRun
from tenx.sandbox import Unisolated, default_sandbox

MIB = 2**20
# A stand-in for Claude Code started as a scout: it keeps the limits it runs
# under in its folder, writes WRITE files of 1 MiB there, waits a little and
# reports as Claude Code does.
STAND_IN = """#!{python}
import json, os, resource, time
names = ("RLIMIT_DATA", "RLIMIT_FSIZE", "RLIMIT_NPROC")
limits = {{name: resource.getrlimit(getattr(resource, name)) for name in names}}
with open("limits.json", "w") as out:
    json.dump(limits, out)
for n in range({write}):
    with open(f"part{{n}}.bin", "wb") as out:
        out.write(os.urandom(2**20))
time.sleep({wait})
print(json.dumps({{"subtype": "success", "num_turns": 1}}))
"""


def tables(count: int) -> list[dict]:
    return [{"table": f"source.table_{n}", "file": f"table_{n}.csv"} for n in range(count)]


class SharedByScoutsTest(unittest.TestCase):
    """Every scout is given the share for the number that run at once."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name).resolve()

    def scouts(self, count: int) -> tuple[list[AgentLimits], mock.Mock]:
        given, lock = [], threading.Lock()

        def agent(folder, command, report, timeout, sandbox, seen, limits=None):
            with lock:
                given.append(limits)
            return AgentRun(0, None)

        with (
            mock.patch.object(engineer, "prepare_scout"),
            mock.patch.object(engineer, "run_agent", side_effect=agent),
            mock.patch.object(engineer, "build_memory", return_value=8 * GIB),
            mock.patch.object(engineer, "build_tasks", return_value=1024),
            mock.patch.object(engineer, "build_disk", return_value=4000) as disk,
        ):
            outcomes = run_scouts(
                self.out,
                self.out / "project",
                self.out / "raw",
                tables(count),
                self.out / "plugin",
                "claude",
                60,
                Unisolated(),
                self.out / "checks.json",
            )
        self.assertEqual(len(outcomes), count)
        return given, disk

    def test_four_tables_each_get_a_quarter(self):
        given, _ = self.scouts(4)
        self.assertEqual(given, [AgentLimits(2 * GIB, 256, 1000)] * 4)

    def test_two_tables_each_get_a_half(self):
        given, _ = self.scouts(2)
        self.assertEqual(given, [AgentLimits(4 * GIB, 512, 2000)] * 2)

    def test_six_tables_share_by_the_four_that_run_at_once(self):
        given, _ = self.scouts(6)
        self.assertEqual(given, [AgentLimits(2 * GIB, 256, 1000)] * 6)

    def test_one_table_keeps_a_whole_agents_limits(self):
        given, _ = self.scouts(1)
        self.assertEqual(given, [AgentLimits(8 * GIB, 1024, 4000)])

    def test_the_disk_is_read_once_for_all_of_them(self):
        _, disk = self.scouts(4)
        disk.assert_called_once_with(self.out)

    def test_no_tables_starts_no_scout(self):
        given, _ = self.scouts(0)
        self.assertEqual(given, [])


class RealScoutsTest(unittest.TestCase):
    """Stand-in scouts started for real run under their share and are held to it."""

    sandbox = Unisolated

    def setUp(self):
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        self.out = Path(out.name).resolve()
        (self.out / "plugin").mkdir()
        tools = tempfile.TemporaryDirectory()
        self.addCleanup(tools.cleanup)
        self.claude = Path(tools.name).resolve() / "claude"

    def scouts(self, count: int, write: int = 0, wait: float = 0):
        self.looked = []
        real_look = engineer.over_limits

        def look(root, memory, tasks, folders, folder_size):
            self.looked.append(memory)
            return real_look(root, memory, tasks, folders, folder_size)

        self.claude.write_text(
            STAND_IN.format(python=sys.executable, write=write, wait=wait), encoding="utf-8"
        )
        self.claude.chmod(0o755)
        with (
            mock.patch.object(
                engineer, "prepare_scout", lambda folder, *_: folder.mkdir(parents=True)
            ),
            mock.patch.object(engineer, "claude_sign_in", return_value=None),
            mock.patch.object(engineer, "build_memory", return_value=8 * GIB),
            mock.patch.object(engineer, "build_tasks", return_value=1024),
            mock.patch.object(engineer, "build_disk", return_value=48 * MIB),
            mock.patch.object(engineer, "over_limits", side_effect=look),
        ):
            return run_scouts(
                self.out,
                self.out / "project",
                self.out / "raw",
                tables(count),
                self.out / "plugin",
                str(self.claude),
                60,
                self.sandbox(),
                self.out / "checks.json",
            )

    def limits(self, table: str) -> dict:
        text = (self.out / "scouts" / table / "limits.json").read_text(encoding="utf-8")
        return json.loads(text)

    def test_each_of_four_runs_under_a_quarter(self):
        # Each waits a second, so that the runner looks at all four.
        outcomes = self.scouts(4, wait=1)
        for outcome in outcomes:
            with self.subTest(table=outcome.table):
                self.assertEqual(outcome.agent.report["subtype"], "success")
                limits = self.limits(outcome.table)
                self.assertEqual(limits["RLIMIT_DATA"], [4 * GIB, 4 * GIB])
                self.assertEqual(limits["RLIMIT_FSIZE"], [12 * MIB, 12 * MIB])
        # What their processes hold together is held to a quarter.
        self.assertGreaterEqual(len(self.looked), 4)
        self.assertEqual(set(self.looked), {2 * GIB})

    def test_a_scout_writing_past_its_share_is_stopped_when_four_run(self):
        outcomes = self.scouts(4, write=20, wait=3)
        self.assertEqual(
            [outcome.agent.stopped for outcome in outcomes],
            ["it wrote more than 12 MiB to its folders"] * 4,
        )
        self.assertEqual([outcome.agent.missing for outcome in outcomes], ["stopped"] * 4)

    def test_the_same_scout_alone_is_not_stopped(self):
        (outcome,) = self.scouts(1, write=20, wait=3)
        self.assertEqual(outcome.agent.stopped, "")
        self.assertEqual(outcome.agent.report["subtype"], "success")
        self.assertEqual(self.limits(outcome.table)["RLIMIT_FSIZE"], [48 * MIB, 48 * MIB])


@needs_sandbox
class SandboxedScoutsTest(RealScoutsTest):
    """In the real sandbox the task limit inside it is the share, less the sandbox's own."""

    sandbox = staticmethod(default_sandbox)

    def test_each_of_four_runs_under_a_quarter_of_the_tasks_in_its_own_namespace(self):
        inside = 1024 // 4 - SANDBOX_OWN_TASKS
        for outcome in self.scouts(4):
            with self.subTest(table=outcome.table):
                tasks = self.limits(outcome.table)["RLIMIT_NPROC"]
                # Set only in a namespace of its own: bubblewrap run as root or setuid makes none.
                self.assertEqual(tasks == [inside, inside], own_user_namespace())


if __name__ == "__main__":
    unittest.main()

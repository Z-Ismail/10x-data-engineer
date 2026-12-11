"""Tests for the limits a comparison's runs share while they run together.

A comparison runs several whole runs at once in one process. While they
run, each run's agents, builds and counting get an equal share of one
build's limits, and no more run at once than leave every agent 1 GiB of
memory, the least Claude Code is known to work under.
"""

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from demo.generate import generate
from tenx import compare, gate
from tenx.compare import (
    PLAN_FILE,
    at_once,
    run_architect,
    run_comparison,
    run_paired,
    run_repairs,
)
from tenx.engineer import AgentLimits
from tenx.gate import GIB

DECLARATION = Path(__file__).parent / "fixtures" / "demo_gate.json"
DEMO_GOAL = Path(__file__).resolve().parent.parent / "demo" / "goal.md"
FREE = 6000


def machine(memory: int, processors: int = 2, free: int = FREE):
    """Patches that make the computer have ``memory`` bytes, ``processors`` and ``free`` bytes."""
    pages = {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": memory // 4096}
    return (
        mock.patch.object(gate.os, "sysconf", side_effect=pages.__getitem__),
        mock.patch.object(gate.os, "cpu_count", return_value=processors),
        mock.patch.object(gate.shutil, "disk_usage", return_value=SimpleNamespace(free=free)),
    )


class AtOnceTest(unittest.TestCase):
    def at(self, whole, asked, agents=1):
        with mock.patch.object(compare, "build_memory", return_value=whole):
            return at_once(asked, agents)

    def test_not_asked_three_when_they_fit(self):
        self.assertEqual(self.at(4 * GIB, None), 3)
        self.assertEqual(self.at(32 * GIB, None, agents=4), 3)

    def test_not_asked_fewer_when_three_do_not_fit(self):
        # Four scouts a run on 4 GiB: one run leaves each scout 1 GiB.
        self.assertEqual(self.at(4 * GIB, None, agents=4), 1)
        self.assertEqual(self.at(8 * GIB, None, agents=4), 2)

    def test_asked_up_to_the_most(self):
        self.assertEqual(self.at(4 * GIB, 4), 4)
        self.assertEqual(self.at(32 * GIB, 8, agents=4), 8)
        self.assertEqual(self.at(4 * GIB, 1, agents=4), 1)

    def test_asked_past_the_most_is_refused_naming_the_most(self):
        with self.assertRaises(ValueError) as caught:
            self.at(4 * GIB, 5)
        # 4,294,967,296 / 5 = 858,993,459 bytes, 819 MiB.
        self.assertEqual(
            str(caught.exception),
            "5 runs at a time would leave each agent 819 MiB of memory, under the 1024 MiB "
            "it needs; this computer allows at most 4",
        )
        with self.assertRaises(ValueError) as caught:
            self.at(32 * GIB, 9, agents=4)
        # 34,359,738,368 / 9 / 4 = 954,437,176 bytes, 910 MiB.
        self.assertIn("each agent 910 MiB", str(caught.exception))
        self.assertIn("at most 8", str(caught.exception))

    def test_one_run_is_always_allowed(self):
        self.assertEqual(self.at(GIB + 1, None, agents=4), 1)
        self.assertEqual(self.at(GIB + 1, 1, agents=4), 1)
        with self.assertRaises(ValueError):
            self.at(GIB + 1, 2, agents=4)

    def test_every_run_leaves_each_agent_a_gibibyte(self):
        for whole in (4 * GIB, 5 * GIB + 7, 32 * GIB - 1, 100 * GIB):
            for agents in (1, 2, 3, 4):
                # The most allowed, found by asking for one more until refused.
                runs = 1
                while True:
                    try:
                        self.at(whole, runs + 1, agents)
                    except ValueError:
                        break
                    runs += 1
                with self.subTest(whole=whole, agents=agents):
                    self.assertGreaterEqual(whole // runs // agents, GIB)
                    self.assertLess(whole // (runs + 1) // agents, GIB)

    def test_a_number_that_is_not_a_whole_number_of_at_least_one_is_refused(self):
        for asked in (0, -1, 1.5, True, "2"):
            with self.subTest(asked=asked), self.assertRaises(ValueError):
                self.at(4 * GIB, asked)


class Recorder:
    """Stands in for a run: records the default limits it would be given."""

    def __init__(self):
        self.seen = []
        self.lock = threading.Lock()

    def look(self, folder):
        limits = AgentLimits.default()
        with self.lock:
            self.seen.append((limits.memory, limits.tasks, gate.build_disk(Path(folder).parent)))

    def engineer(self, raw, goal, checks, out, claude, scouts, cross_source):
        self.look(out)

    def graph(self, raw, goal, checks, out, claude, **options):
        self.look(out)


class SharedRunsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.out = root / "comparison"
        self.datasets = {}
        for name, tables in (("s1-200", 4), ("s7-1000", 2)):
            folder = root / "data" / name
            folder.mkdir(parents=True)
            for number in range(tables):
                (folder / f"t{number}.csv").write_text("a\n1\n", encoding="utf-8")
            self.datasets[name] = folder
        self.lines = []
        self.recorder = Recorder()

    def start(self, patches):
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def common(self):
        return (self.datasets, DEMO_GOAL, DECLARATION, self.out)

    def assert_shared(self, runs):
        # 16 GiB: half is 8 GiB; two processors: 1,024 tasks; 6,000 free: 3,000.
        expected = (8 * GIB // runs, 1024 // runs, 3000 // runs)
        self.assertTrue(self.recorder.seen)
        self.assertEqual(set(self.recorder.seen), {expected})
        self.assertEqual(AgentLimits.default(), AgentLimits(8 * GIB, 1024))

    def test_arms_without_scouts_share_by_three(self):
        self.start(machine(16 * GIB))
        run_comparison(
            *self.common(),
            arms=("alone", "cross-source"),
            trials=1,
            runner=self.recorder.engineer,
            progress=self.lines.append,
        )
        self.assertEqual(len(self.recorder.seen), 4)
        self.assert_shared(3)

    def test_arms_with_scouts_run_fewer_so_each_scout_keeps_a_gibibyte(self):
        # Four tables, so four scouts a run: 8 GiB allows two runs at once.
        self.start(machine(16 * GIB))
        run_comparison(
            *self.common(), trials=1, runner=self.recorder.engineer, progress=self.lines.append
        )
        self.assert_shared(2)

    def test_too_many_runs_with_scouts_are_refused_before_anything_is_written(self):
        self.start(machine(16 * GIB))
        with self.assertRaises(ValueError) as caught:
            run_comparison(
                *self.common(),
                trials=1,
                parallel=3,
                runner=self.recorder.engineer,
                progress=self.lines.append,
            )
        self.assertIn("this computer allows at most 2", str(caught.exception))
        self.assertFalse((self.out / PLAN_FILE).exists())
        self.assertEqual(self.recorder.seen, [])

    def test_the_number_asked_is_the_share(self):
        self.start(machine(16 * GIB))
        run_comparison(
            *self.common(),
            arms=("alone",),
            trials=1,
            parallel=5,
            runner=self.recorder.engineer,
            progress=self.lines.append,
        )
        self.assert_shared(5)

    def test_the_whole_comes_back_after_a_run_fails(self):
        self.start(machine(16 * GIB))

        def broken(raw, goal, checks, out, claude, scouts, cross_source):
            raise RuntimeError("the runner broke")

        with self.assertRaises(RuntimeError):
            run_comparison(
                *self.common(), arms=("alone",), trials=1, runner=broken, progress=self.lines.append
            )
        self.assertEqual(AgentLimits.default(), AgentLimits(8 * GIB, 1024))

    def test_paired_repairs_and_architect_share_too(self):
        self.start(machine(16 * GIB))
        run = self.recorder.graph
        run_paired(
            *self.common(),
            trials=1,
            runners={"default": run, "graph": run},
            progress=self.lines.append,
        )
        self.assert_shared(3)
        self.recorder.seen.clear()
        self.out = self.out.with_name("repairs")
        run_repairs(*self.common(), trials=1, runner=run, progress=self.lines.append)
        self.assert_shared(3)
        # The architect's comparison reads the declared rows from real data.
        root = self.out.parent
        self.datasets = {"a": root / "demo-a"}
        generate(11, 20, self.datasets["a"], root / "answers-a")
        self.recorder.seen.clear()
        self.out = root / "architect"
        run_architect(*self.common(), trials=1, runner=run, progress=self.lines.append)
        self.assert_shared(3)

    def test_paired_refuses_more_than_fit(self):
        self.start(machine(4 * GIB))
        with self.assertRaises(ValueError) as caught:
            run_paired(*self.common(), trials=1, parallel=5, runners={"default": 0, "graph": 0})
        self.assertIn("at most 4", str(caught.exception))
        self.assertFalse((self.out / PLAN_FILE).exists())


if __name__ == "__main__":
    unittest.main()

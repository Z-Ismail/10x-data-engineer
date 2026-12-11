"""Tests for the limits the rates measurements' runs share while they run together.

The review, diagnosis and fix measurements each run several runs at once in
one process. While they run, every run's agents, builds and counting get an
equal share of one build's limits, and no more run at once than leave each
agent 1 GiB of memory.
"""

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from test_diagnosis_rates_measure import write_bed
from test_review_rates_measure import ROLE, Backend, Profiler, bed

from tenx import diagnosis_rates, fix_rates, gate, review_rates
from tenx.engineer import AgentLimits
from tenx.gate import GIB

WHOLE = AgentLimits(memory=8 * GIB, tasks=1024)


def machine(memory: int):
    """Patches that make the computer have ``memory`` bytes, two processors and 6,000 bytes free."""
    pages = {"SC_PAGE_SIZE": 4096, "SC_PHYS_PAGES": memory // 4096}
    return (
        mock.patch.object(gate.os, "sysconf", side_effect=pages.__getitem__),
        mock.patch.object(gate.os, "cpu_count", return_value=2),
        mock.patch.object(gate.shutil, "disk_usage", return_value=SimpleNamespace(free=6000)),
    )


class Recorder:
    """Stands in for one run: records the default limits it would be given, then fails."""

    def __init__(self, error=RuntimeError):
        self.seen = []
        self.error = error
        self.lock = threading.Lock()

    def __call__(self, *args, **options):
        limits = AgentLimits.default()
        with self.lock:
            self.seen.append((limits.memory, limits.tasks, gate.build_disk(Path("/"))))
        raise self.error("a stand-in run")


class Validator:
    """A review's validator that records the limits, then fails as a platform would."""

    name = "stand-in"

    def __init__(self, recorder):
        self.validate = recorder

    def capabilities(self):
        return frozenset()


class RatesLimitsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.datasets = {}
        for name in ("s1", "s7"):
            (self.root / name).mkdir()
            self.datasets[name] = self.root / name
        (self.root / "goal.md").write_text("goal\n")
        (self.root / "checks.json").write_text("{}\n")
        self.out = self.root / "measure"

    def machine(self, memory):
        for patch in machine(memory):
            patch.start()
            self.addCleanup(patch.stop)

    def files(self):
        return self.datasets, self.root / "goal.md", self.root / "checks.json", self.out

    def place(self, name):
        """A new folder for one measurement's bed."""
        folder = self.root / name
        number = 1
        while folder.exists():
            number += 1
            folder = self.root / f"{name}-{number}"
        folder.mkdir()
        return folder

    def diagnose(self, recorder, **options):
        bed = write_bed(self.place("diagnosis"))
        return diagnosis_rates.measure(
            bed, *self.files(), lambda out: recorder, progress=lambda line: None, **options
        )

    def fix(self, recorder, **options):
        bed = write_bed(self.place("fix"))
        return fix_rates.measure(
            bed, *self.files(), lambda out: recorder, progress=lambda line: None, **options
        )

    def review(self, recorder, **options):
        projects = {"p1": ("good", "select 1\n"), "p2": ("good", "select 2\n")}
        kit = review_rates.Kit(Validator(recorder), Backend(), ROLE, None, lambda work: None)
        return review_rates.measure(
            bed(self.place("review"), projects),
            *self.files(),
            lambda out: kit,
            Profiler(),
            progress=lambda line: None,
            **options,
        )

    def assert_shared(self, recorder, runs, count=4):
        # 16 GiB: half is 8 GiB; two processors: 1,024 tasks; 6,000 free: 3,000.
        self.assertEqual(len(recorder.seen), count)
        self.assertEqual(set(recorder.seen), {(8 * GIB // runs, 1024 // runs, 3000 // runs)})
        self.assertEqual(AgentLimits.default(), WHOLE)

    def test_by_default_three_runs_share_the_limits(self):
        self.machine(16 * GIB)
        # Two projects on two datasets; a fix runs each with and without the diagnosis.
        for name, measure, error, count in (
            ("diagnosis", self.diagnose, RuntimeError, 4),
            ("fix", self.fix, RuntimeError, 8),
            ("review", self.review, OSError, 4),
        ):
            recorder = Recorder(error)
            with self.subTest(name):
                measure(recorder)
                self.assert_shared(recorder, 3, count)
            self.out = self.root / f"after-{name}"

    def test_the_number_asked_is_the_share(self):
        self.machine(16 * GIB)
        recorder = Recorder()
        self.diagnose(recorder, parallel=8)
        self.assert_shared(recorder, 8)

    def test_more_than_fit_are_refused_before_anything_is_written(self):
        self.machine(4 * GIB)
        for name, measure in (
            ("diagnosis", self.diagnose),
            ("fix", self.fix),
            ("review", self.review),
        ):
            recorder = Recorder(OSError)
            with self.subTest(name), self.assertRaises(ValueError) as caught:
                measure(recorder, parallel=5)
            self.assertIn("this computer allows at most 4", str(caught.exception))
            self.assertFalse(self.out.exists())
            self.assertEqual(recorder.seen, [])


if __name__ == "__main__":
    unittest.main()

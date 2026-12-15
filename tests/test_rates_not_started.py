"""The reviewer measurement keeps no result for an agent that did not start.

Such an item is left without a record, said in the progress line and done
again on the next start; a session that ended without a report for any
other reason is still recorded and scored against the agent.
"""

import json
import tempfile
import unittest
from pathlib import Path

import test_review_rates_measure as review_runs

from tenx import review_rates
from tenx.ports import AgentDidNotStart, AgentRun, PlatformError

IDLE = AgentRun(1, None, message="error: Failed to start", ran_for=0.3, wrote=False)
QUIET = AgentRun(1, None, ran_for=5.0, wrote=False)


class Backend(review_runs.Backend):
    """Does not start on a model saying ``idle``; ends with no report on ``quiet``."""

    def run(self, role, workspace, report_file, timeout, sandbox=None, mounts=None):
        text = (Path(workspace) / "project" / "models" / "stg_a.sql").read_text()
        if "idle" in text:
            self.calls.append(text)
            return IDLE
        if "quiet" in text:
            self.calls.append(text)
            return QUIET
        return super().run(role, workspace, report_file, timeout, sandbox, mounts)


class ReviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        projects = {
            "p1": ("defect", review_runs.SQL),
            "p2": ("good", "select\n    idle\nfrom x\n"),
            "p3": ("good", "select\n    quiet\nfrom x\n"),
        }
        self.bed = review_runs.bed(self.root, projects)
        (self.root / "s1").mkdir()
        (self.root / "GOAL.md").write_text("goal\n")
        (self.root / "checks.json").write_text("{}\n")
        self.out = self.root / "out"
        self.backend, self.lines = Backend(), []

    def measure(self) -> str:
        return review_rates.measure(
            self.bed,
            {"s1": self.root / "s1"},
            self.root / "GOAL.md",
            self.root / "checks.json",
            self.out,
            lambda out: review_rates.Kit(
                review_runs.Validator(), self.backend, review_runs.ROLE, None, lambda work: None
            ),
            review_runs.Profiler(),
            parallel=1,
            progress=self.lines.append,
        )

    def test_an_error_is_a_platform_error(self):
        self.assertTrue(issubclass(AgentDidNotStart, PlatformError))

    def test_a_reviewer_that_did_not_start_is_reviewed_again_next_time(self):
        text = self.measure()
        reviews = self.out / review_rates.REVIEWS_DIR / "s1"
        self.assertFalse((reviews / "p2" / review_rates.REVIEW_RECORD).exists())
        self.assertIn(
            "s1 p2: error: the reviewer did not start: it ended after 0.30 s and wrote "
            "nothing (exit 1: error: Failed to start)",
            "\n".join(self.lines),
        )
        self.assertIn("1 of 3 reviews not done yet", text)
        # A session that ended with no report for another reason is scored.
        quiet = json.loads((reviews / "p3" / review_rates.REVIEW_RECORD).read_text())
        self.assertIsNone(quiet["answer"])
        self.backend = review_runs.Backend()
        self.measure()
        self.assertEqual(self.backend.calls, ["select\n    idle\nfrom x\n"])
        self.assertTrue((reviews / "p2" / review_rates.REVIEW_RECORD).is_file())


if __name__ == "__main__":
    unittest.main()

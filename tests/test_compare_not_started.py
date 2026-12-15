"""A run in which an agent did not start has no verdict in any comparison."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tenx.compare import (
    ARCHITECT,
    ARCHITECT_ARMS,
    PAIRED,
    PAIRED_ARMS,
    REPAIR_ARM,
    REPAIRS,
    RUNS_DIR,
    Trial,
    _execute,
    not_started,
    outcome,
    render,
    render_paired,
    render_repairs,
    rounds,
    summarise,
    summarise_paired,
    summarise_repairs,
    write_plan,
)

DNS = "did not start"


def leave(out: Path, trial: Trial, gate: str, *rows: tuple[str, str]) -> None:
    """Write a finished run's usage.json: its verdict and (role, outcome) rows."""
    folder = out / RUNS_DIR / trial.folder
    folder.mkdir(parents=True, exist_ok=True)
    roles = [
        {"role": role, "outcome": result, "cost_usd": 0.1, "cost_known": True}
        for role, result in rows
    ]
    (folder / "usage.json").write_text(json.dumps({"gate": gate, "roles": roles}))


class Folder(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.out)


class OutcomeTest(Folder):
    def test_a_run_whose_agent_did_not_start_has_no_verdict(self):
        for gate in ("PASS", "FAIL"):
            with self.subTest(gate=gate):
                trial = Trial("d", "alone", 1)
                leave(self.out, trial, gate, ("engineer", DNS))
                self.assertIsNone(outcome(self.out, trial).gate)
                self.assertEqual(not_started(self.out, trial), ("engineer",))

    def test_any_role_counts(self):
        trial = Trial("d", "both", 1)
        rows = [("scout raw_crm", DNS), ("cross-source", "success")]
        leave(self.out, trial, "FAIL", *rows, ("engineer", "success"))
        self.assertIsNone(outcome(self.out, trial).gate)
        self.assertEqual(not_started(self.out, trial), ("scout raw_crm",))

    def test_other_endings_keep_the_verdict(self):
        for ending in ("no report", "timed out", "stopped", "success", "error_max_turns"):
            with self.subTest(ending=ending):
                trial = Trial("d", "alone", 1)
                leave(self.out, trial, "FAIL", ("engineer", ending))
                self.assertEqual(outcome(self.out, trial).gate, "FAIL")
                self.assertEqual(not_started(self.out, trial), ())

    def test_a_run_without_a_ledger_names_no_role(self):
        self.assertEqual(not_started(self.out, Trial("d", "alone", 1)), ())

    def test_a_repairing_run_whose_repair_did_not_start_has_no_rounds(self):
        trial = Trial("d", REPAIR_ARM, 1)
        rows = [("engineer", "success"), ("engineer repair 1", DNS)]
        leave(self.out, trial, "FAIL", *rows)
        found = rounds(self.out, trial)
        self.assertIsNone(found.first)
        self.assertIsNone(found.final)


class SummaryTest(Folder):
    def test_arm_comparison_leaves_the_run_out(self):
        order = write_plan(self.out, ["d"], ["alone", "both"], 1, 0)
        for trial in order:
            leave(self.out, trial, "PASS", ("engineer", "success"))
        idle = next(t for t in order if t.arm == "both")
        leave(self.out, idle, "FAIL", ("engineer", DNS))
        summary = summarise(self.out)
        both = next(arm for arm in summary.arms if arm.arm == "both")
        self.assertEqual((both.tally.passes, both.tally.runs, both.no_verdict), (0, 0, 1))
        self.assertEqual(summary.without_verdict, (idle,))

    def test_paired_comparison_leaves_the_pair_out(self):
        order = write_plan(self.out, ["a", "b"], PAIRED_ARMS, 1, 0, mode=PAIRED)
        for trial in order:
            leave(self.out, trial, "PASS", ("engineer", "success"))
        leave(self.out, Trial("a", "graph", 1), "FAIL", ("engineer", DNS))
        summary = summarise_paired(self.out)
        self.assertEqual(summary.pairs.n, 1)
        self.assertEqual(summary.pairs.both, 1)
        self.assertEqual(summary.left_out, ("a/1",))

    def test_repair_comparison_leaves_the_run_out(self):
        order = write_plan(self.out, ["a", "b"], [REPAIR_ARM], 1, 0, mode=REPAIRS)
        for trial in order:
            leave(self.out, trial, "PASS", ("engineer", "success"))
        idle = Trial("b", REPAIR_ARM, 1)
        leave(self.out, idle, "FAIL", ("engineer", "success"), ("engineer repair 1", DNS))
        summary = summarise_repairs(self.out)
        self.assertEqual(summary.pairs.n, 1)
        self.assertEqual(summary.left_out, (idle.folder,))

    def test_architect_comparison_leaves_the_run_out(self):
        order = write_plan(self.out, ["d"], ARCHITECT_ARMS, 1, 0, mode=ARCHITECT)
        for trial in order:
            leave(self.out, trial, "PASS", ("engineer", "success"))
        idle = Trial("d", ARCHITECT, 1)
        leave(self.out, idle, "FAIL", ("architect", DNS), ("engineer", "success"))
        summary = summarise(self.out)
        architect = next(arm for arm in summary.arms if arm.arm == ARCHITECT)
        self.assertEqual((architect.tally.runs, architect.no_verdict), (0, 1))
        self.assertEqual(summary.agreements, ())


class ResumeTest(Folder):
    def test_a_second_start_runs_it_again_in_a_fresh_folder(self):
        order = write_plan(self.out, ["d"], ["alone", "both"], 1, 0)
        done, idle = order
        leave(self.out, done, "PASS", ("engineer", "success"))
        leave(self.out, idle, "FAIL", ("engineer", DNS))
        (self.out / RUNS_DIR / idle.folder / "left.txt").write_text("from the first start")
        called = []

        def call(trial, folder):
            called.append(trial)
            self.assertFalse(folder.exists())
            leave(self.out, trial, "FAIL", ("engineer", "success"))

        notes = []
        _execute(self.out, order, call, 1, notes.append)
        self.assertEqual(called, [idle])
        self.assertEqual(outcome(self.out, idle).gate, "FAIL")
        self.assertEqual(notes, [f"[2/2] {idle.folder}: gate FAIL"])

    def test_a_run_that_still_did_not_start_says_so(self):
        order = write_plan(self.out, ["d"], ["alone"], 1, 0)

        def call(trial, folder):
            leave(self.out, trial, "FAIL", ("cross-source", DNS), ("engineer", DNS))

        notes = []
        _execute(self.out, order, call, 1, notes.append)
        expected = "[1/1] d/alone/1: no gate verdict: did not start: cross-source, engineer"
        self.assertEqual(notes, [expected])


class ReportTest(Folder):
    def test_arm_report_names_the_roles(self):
        order = write_plan(self.out, ["d"], ["alone", "both"], 1, 0)
        leave(self.out, Trial("d", "alone", 1), "FAIL", ("engineer", DNS))
        summary = summarise(self.out)
        lines = render(summary).splitlines()
        start = lines.index("runs with no gate verdict, not counted:")
        self.assertEqual(
            lines[start + 1 : start + 3],
            [
                f"  {t.folder}" + (" (did not start: engineer)" if t.arm == "alone" else "")
                for t in order
            ],
        )
        self.assertEqual(summary.to_dict()["did_not_start"], {"d/alone/1": ["engineer"]})

    def test_paired_report_names_the_arm_and_role(self):
        write_plan(self.out, ["a", "b"], PAIRED_ARMS, 1, 0, mode=PAIRED)
        leave(self.out, Trial("a", "default", 1), "PASS", ("engineer", "success"))
        leave(self.out, Trial("a", "graph", 1), "FAIL", ("cross-source", DNS))
        for arm in PAIRED_ARMS:
            leave(self.out, Trial("b", arm, 1), "PASS", ("engineer", "success"))
        summary = summarise_paired(self.out)
        lines = render_paired(summary).splitlines()
        start = lines.index("pairs without both gate verdicts, not counted:")
        self.assertEqual(
            lines[start + 1 :],
            [
                "  a/1 (did not start: graph cross-source)",
                "",
                "cost is Claude Code's own estimate, not a bill",
            ],
        )
        self.assertEqual(summary.to_dict()["did_not_start"], {"a/1": ["graph cross-source"]})

    def test_repair_report_names_the_round(self):
        write_plan(self.out, ["a", "b"], [REPAIR_ARM], 1, 0, mode=REPAIRS)
        leave(self.out, Trial("b", REPAIR_ARM, 1), "PASS", ("engineer", "success"))
        rows = [("engineer", "success"), ("engineer repair 1", DNS)]
        leave(self.out, Trial("a", REPAIR_ARM, 1), "FAIL", *rows)
        summary = summarise_repairs(self.out)
        lines = render_repairs(summary).splitlines()
        start = lines.index("runs without a gate verdict, not counted:")
        self.assertEqual(
            lines[start + 1 : start + 3], ["  a/repair/1 (did not start: engineer repair 1)", ""]
        )
        self.assertEqual(summary.to_dict()["did_not_start"], {"a/repair/1": ["engineer repair 1"]})

    def test_reports_with_nothing_counted_still_say_why(self):
        write_plan(self.out, ["a"], PAIRED_ARMS, 1, 0, mode=PAIRED)
        leave(self.out, Trial("a", "default", 1), "FAIL", ("engineer", DNS))
        self.assertTrue(
            render_paired(summarise_paired(self.out)).endswith(
                "no pairs to compare yet\n\npairs without both gate verdicts, not counted:\n"
                "  a/1 (did not start: default engineer)\n"
            )
        )
        repairs = self.out / "repairs"
        repairs.mkdir()
        write_plan(repairs, ["a"], [REPAIR_ARM], 1, 0, mode=REPAIRS)
        leave(repairs, Trial("a", REPAIR_ARM, 1), "FAIL", ("engineer", DNS))
        self.assertTrue(
            render_repairs(summarise_repairs(repairs)).endswith(
                "no runs to compare yet\n\nruns without a gate verdict, not counted:\n"
                "  a/repair/1 (did not start: engineer)\n"
            )
        )


if __name__ == "__main__":
    unittest.main()

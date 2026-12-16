"""Tests for the records a run passes between its steps."""

import hashlib
import shutil
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from pydantic import ValidationError

from tenx.domain import (
    AgentFinding,
    ApprovalDecision,
    ArtefactRef,
    CostRecord,
    EngineeringRequest,
    Evidence,
    ExecutionPlan,
    Record,
    RecordError,
    ResourceBudget,
    Usd,
    ValidationResult,
)
from tenx.ledger import role_usage
from tenx.policy import Budget, Policy
from tenx.ports import CheckResult, ValidationReport

HASH = "a" * 64


class Priced(Record):
    usd: Usd


def is_json_only(value) -> bool:
    if value is None or isinstance(value, (str, bool, int)):
        return not isinstance(value, float)
    if isinstance(value, list):
        return all(is_json_only(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and is_json_only(v) for k, v in value.items())
    return False


def finding(**changes) -> dict:
    value = {
        "agent": "cross-source",
        "claim": "billing customers match CRM accounts on the email domain",
        "kind": "inference",
        "evidence": [{"kind": "file", "ref": "overlap.txt", "detail": "79% of domains found"}],
        "confidence": "high",
        "assets": ["customers.email", "accounts.email"],
        "next_action": "match on the domain after lower case and trimming",
        "risks": ["free mail domains would match unrelated customers"],
        "open_questions": [],
    }
    value.update(changes)
    return value


class AmountTest(unittest.TestCase):
    def test_amounts_follow_the_policy_rule(self):
        self.assertEqual(Priced.load({"usd": "0.10"}).usd, Decimal("0.10"))
        self.assertEqual(Priced.load({"usd": "0.10"}).dump(), {"usd": "0.10"})
        # A float is read through its shortest text, not its binary value.
        self.assertEqual(Priced.load({"usd": 0.1}).usd, Decimal("0.1"))
        self.assertEqual(Priced.load({"usd": 2}).dump(), {"usd": "2"})

    def test_bad_amounts_are_refused_with_the_field(self):
        for bad in ["1e3", "-1", "NaN", True, "0.12345", "", None, [1]]:
            with self.subTest(bad=bad), self.assertRaises(RecordError) as caught:
                Priced.load({"usd": bad})
            self.assertIn("not a valid Priced: usd:", str(caught.exception))


class RecordTest(unittest.TestCase):
    def test_a_finding_reads_back_equal_and_is_json_only(self):
        record = AgentFinding.load(finding())
        dumped = record.dump()
        self.assertTrue(is_json_only(dumped))
        self.assertEqual(dumped, finding())
        self.assertEqual(AgentFinding.load(dumped), record)
        self.assertEqual(
            record.evidence,
            (Evidence(kind="file", ref="overlap.txt", detail="79% of domains found"),),
        )

    def test_defaults_are_written_out(self):
        record = AgentFinding.load(
            {"agent": "qa", "claim": "c", "kind": "fact", "confidence": "low"}
        )
        self.assertEqual(
            record.dump(),
            {
                "agent": "qa",
                "claim": "c",
                "kind": "fact",
                "evidence": [],
                "confidence": "low",
                "assets": [],
                "next_action": "",
                "risks": [],
                "open_questions": [],
            },
        )

    def test_records_cannot_be_changed(self):
        record = AgentFinding.load(finding())
        with self.assertRaises(ValidationError):
            record.claim = "something else"

    def test_wrong_values_are_refused_with_the_field(self):
        cases = {
            "kind: Input should be": finding(kind="guess"),
            "confidence: Input should be": finding(confidence="certain"),
            "claim: String should have at least 1 character": finding(claim=""),
            "agent: Input should be a valid string": finding(agent=7),
            "evidence: Input should be a valid array": finding(evidence={"kind": "file"}),
            "evidence.0.kind: Input should be": finding(evidence=[{"kind": "log", "ref": "x"}]),
            "evidence.0.extra: Extra inputs are not permitted": finding(
                evidence=[{"kind": "file", "ref": "x", "extra": 1}]
            ),
            "surprise: Extra inputs are not permitted": finding(surprise=True),
            "assets.0: Input should be a valid string": finding(assets=[1]),
        }
        for expected, value in cases.items():
            with self.subTest(expected=expected), self.assertRaises(RecordError) as caught:
                AgentFinding.load(value)
            self.assertIn(expected, str(caught.exception))
        missing = finding()
        del missing["claim"]
        with self.assertRaises(RecordError) as caught:
            AgentFinding.load(missing)
        self.assertIn("claim: Field required", str(caught.exception))

    def test_values_that_are_not_json_are_refused(self):
        for bad in [Decimal(1), {1, 2}, float("nan"), Path("x")]:
            with self.subTest(bad=bad), self.assertRaises(RecordError) as caught:
                AgentFinding.load(finding(next_action=bad))
            self.assertIn("not a valid AgentFinding: not JSON", str(caught.exception))


class ArtefactRefTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder)

    def ref(self, **changes) -> dict:
        value = {"name": "goal", "path": "/x/goal.md", "kind": "file", "sha256": HASH, "attempt": 1}
        value.update(changes)
        return value

    def test_counts_and_hashes_are_checked(self):
        for field, bad in [
            ("attempt", True),
            ("attempt", "1"),
            ("attempt", 1.0),
            ("attempt", -1),
            ("sha256", "A" * 64),
            ("sha256", "a" * 63),
            ("kind", "link"),
            ("path", ""),
        ]:
            with self.subTest(field=field, bad=bad), self.assertRaises(RecordError) as caught:
                ArtefactRef.load(self.ref(**{field: bad}))
            self.assertIn(f"not a valid ArtefactRef: {field}:", str(caught.exception))
        self.assertEqual(ArtefactRef.load(self.ref()).dump(), self.ref())
        self.assertTrue(is_json_only(ArtefactRef.load(self.ref()).dump()))

    def test_a_file_is_referred_to_by_the_hash_of_its_bytes(self):
        path = self.folder / "goal.md"
        path.write_bytes(b"Build the staging models.\n")
        ref = ArtefactRef.of("goal", path, attempt=2)
        expected = hashlib.sha256(b"Build the staging models.\n").hexdigest()
        self.assertEqual(ref.dump(), self.ref(path=str(path), sha256=expected, attempt=2))
        self.assertTrue(ref.unchanged())
        path.write_bytes(b"Build the marts.\n")
        self.assertFalse(ref.unchanged())
        path.unlink()
        self.assertFalse(ref.unchanged())

    def test_a_folder_hash_covers_each_file_and_its_place(self):
        project = self.folder / "project"
        (project / "models").mkdir(parents=True)
        (project / "dbt_project.yml").write_bytes(b"name: demo\n")
        (project / "models" / "stg.sql").write_bytes(b"select 1\n")
        (project / "models" / ".stg.sql.123.tmp").write_bytes(b"half written")
        first = hashlib.sha256(b"name: demo\n").hexdigest()
        second = hashlib.sha256(b"select 1\n").hexdigest()
        listing = f'{{"dbt_project.yml":"{first}","models/stg.sql":"{second}"}}'
        ref = ArtefactRef.of("project", project)
        self.assertEqual(ref.kind, "folder")
        self.assertEqual(ref.attempt, 0)
        self.assertEqual(ref.sha256, hashlib.sha256(listing.encode()).hexdigest())
        self.assertTrue(ref.unchanged())
        # The same bytes in another place are another folder.
        (project / "models" / "stg.sql").rename(project / "stg.sql")
        self.assertFalse(ref.unchanged())

    def test_a_missing_path_is_refused(self):
        with self.assertRaises(FileNotFoundError):
            ArtefactRef.of("goal", self.folder / "missing.md")


def report(cost, basis="list", subtype="success") -> dict:
    return {
        "subtype": subtype,
        "num_turns": 18,
        "duration_ms": 34600,
        "total_cost_usd": cost,
        "permission_denials": [],
        "modelUsage": {
            "claude-sonnet": {
                "inputTokens": 20,
                "cacheCreationInputTokens": 5000,
                "cacheReadInputTokens": 120000,
                "outputTokens": 3000,
                "costBasis": basis,
            },
            "claude-haiku": {
                "inputTokens": 1177,
                "cacheCreationInputTokens": 0,
                "cacheReadInputTokens": 0,
                "outputTokens": 40,
                "costBasis": "list",
            },
        },
    }


def settled(kind, usage, did_not_start=False):
    budget = Budget()
    reservation = budget.reserve(usage.role, kind)
    return budget.settle(reservation, usage.cost_usd, usage.cost_known, did_not_start)


class CostRecordTest(unittest.TestCase):
    def record(self, usage, settlement=None) -> CostRecord:
        return CostRecord.of("run-1", "engineer", 2, "claude-code", usage, settlement)

    def test_a_measured_call_is_charged_its_cost(self):
        usage = role_usage("engineer", report(0.1116))
        record = self.record(usage, settled("engineer", usage))
        self.assertEqual(
            record.dump(),
            {
                "run_id": "run-1",
                "node": "engineer",
                "role": "engineer",
                "attempt": 2,
                "backend": "claude-code",
                "outcome": "success",
                "turns": 18,
                "duration_ms": 34600,
                "refused_calls": 0,
                "models": [
                    {
                        "model": "claude-sonnet",
                        "input": 20,
                        "cache_write": 5000,
                        "cache_read": 120000,
                        "output": 3000,
                        "cost_basis": "list",
                    },
                    {
                        "model": "claude-haiku",
                        "input": 1177,
                        "cache_write": 0,
                        "cache_read": 0,
                        "output": 40,
                        "cost_basis": "list",
                    },
                ],
                "estimated_usd": "0.1116",
                "cost_basis": "estimate",
                "reserved_usd": "0.75",
                "charged_usd": "0.1116",
                "overshoot_usd": "0",
            },
        )
        self.assertEqual(CostRecord.load(record.dump()), record)

    def test_a_call_past_its_cap_shows_the_overshoot(self):
        # 0.8123 against the engineer's cap of 0.75: 0.0623 over.
        usage = role_usage("engineer", report(0.8123, subtype="error_max_budget_usd"))
        dumped = self.record(usage, settled("engineer", usage)).dump()
        self.assertEqual(
            (dumped["charged_usd"], dumped["overshoot_usd"], dumped["outcome"]),
            ("0.8123", "0.0623", "error_max_budget_usd"),
        )
        # A cost reported with more places than the policy's keeps them all.
        usage = role_usage("scout", report(0.0455485))
        dumped = self.record(usage, settled("scout", usage)).dump()
        self.assertEqual((dumped["charged_usd"], dumped["overshoot_usd"]), ("0.0455485", "0"))

    def test_a_call_with_no_known_cost_is_charged_its_reservation(self):
        for usage in [
            role_usage("engineer", None, "timed out"),
            role_usage("engineer", report(0.2, basis="unknown")),
        ]:
            with self.subTest(outcome=usage.outcome):
                dumped = self.record(usage, settled("engineer", usage)).dump()
                self.assertEqual((dumped["estimated_usd"], dumped["cost_basis"]), (None, "unknown"))
                self.assertEqual((dumped["charged_usd"], dumped["overshoot_usd"]), ("0.75", "0"))
        dumped = self.record(role_usage("engineer", None, "timed out")).dump()
        self.assertEqual((dumped["turns"], dumped["models"]), (None, []))

    def test_a_call_that_did_not_start_is_charged_nothing(self):
        usage = role_usage("engineer", None, "did not start")
        record = self.record(usage, settled("engineer", usage, did_not_start=True))
        dumped = record.dump()
        self.assertEqual((dumped["estimated_usd"], dumped["cost_basis"]), (None, "unknown"))
        self.assertEqual(
            (dumped["reserved_usd"], dumped["charged_usd"], dumped["overshoot_usd"]),
            ("0.75", "0", "0"),
        )
        self.assertTrue(record.did_not_start)
        self.assertEqual(CostRecord.load(dumped), record)
        # A run settled before such calls were free charged its whole
        # reservation; that record still loads, and says it was charged.
        older = CostRecord.load({**dumped, "charged_usd": "0.75"})
        self.assertFalse(older.did_not_start)
        # Nothing else is charged nothing, and a call that did not start is
        # charged nothing or its whole reservation, nothing between.
        no_report = self.record(role_usage("engineer", None, "no report"))
        for changes in [
            {"charged_usd": "0.10"},
            {"charged_usd": "0", "overshoot_usd": "0.01"},
            {**no_report.dump(), "reserved_usd": "0.75", "charged_usd": "0", "overshoot_usd": "0"},
        ]:
            with self.subTest(changes=changes), self.assertRaises(RecordError):
                CostRecord.load({**dumped, **changes})
        for other in ["no report", "timed out", "interrupted"]:
            with self.subTest(outcome=other):
                self.assertFalse(
                    CostRecord.load(
                        {**dumped, "outcome": other, "charged_usd": "0.75"}
                    ).did_not_start
                )

    def test_a_call_not_reserved_has_no_settlement(self):
        dumped = self.record(role_usage("engineer", report(0.1))).dump()
        self.assertEqual(
            (dumped["reserved_usd"], dumped["charged_usd"], dumped["overshoot_usd"]),
            (None, None, None),
        )

    def test_figures_that_do_not_add_up_are_refused(self):
        usage = role_usage("engineer", report(0.1116))
        good = self.record(usage, settled("engineer", usage)).dump()
        for changes in [
            {"charged_usd": "0.75"},
            {"overshoot_usd": "0.01"},
            {"charged_usd": None},
            {"reserved_usd": "0.10"},
            {"cost_basis": "unknown"},
        ]:
            with self.subTest(changes=changes), self.assertRaises(RecordError):
                CostRecord.load({**good, **changes})
        for field, bad in [("turns", True), ("estimated_usd", "-0.1"), ("cost_basis", "list")]:
            with self.subTest(field=field), self.assertRaises(RecordError) as caught:
                CostRecord.load({**good, field: bad})
            self.assertIn(f"CostRecord: {field}:", str(caught.exception))


class ResourceBudgetTest(unittest.TestCase):
    def test_the_policy_reads_back_equal(self):
        rules = Policy(
            run_usd=Decimal("3.5"),
            call_usd={
                "engineer": Decimal("1.25"),
                "cross-source": Decimal("0.3"),
                "scout": Decimal(0),
            },
            typical_usd={
                "engineer": Decimal("0.21"),
                "cross-source": Decimal("0.07"),
                "scout": Decimal(0),
            },
            approve_above_usd=Decimal(7),
        )
        for policy in [Policy(), rules]:
            with self.subTest(policy=policy):
                budget = ResourceBudget.of(policy)
                self.assertEqual(budget.to_policy(), policy)
                self.assertEqual(ResourceBudget.load(budget.dump()), budget)
        self.assertEqual(ResourceBudget.of(rules).dump()["call_usd"]["engineer"], "1.25")

    def test_a_policy_that_could_not_run_is_refused(self):
        good = ResourceBudget.of(Policy()).dump()
        cases = [
            ({"call_usd": {**good["call_usd"], "engineer": "3.00"}}, "more than the run's ceiling"),
            ({"call_usd": {**good["call_usd"], "architect": "0.40"}}, "unknown kinds"),
            ({"typical_usd": {"engineer": "0.20"}}, "is missing"),
            ({"run_usd": "1e3"}, "run_usd:"),
        ]
        for changes, expected in cases:
            with self.subTest(expected=expected), self.assertRaises(RecordError) as caught:
                ResourceBudget.load({**good, **changes})
            self.assertIn(expected, str(caught.exception))


def request(**changes) -> dict:
    value = {
        "run_id": "run-1",
        "raw": "demo/data",
        "goal": "demo/goal.md",
        "declaration": "tests/fixtures/demo_gate.json",
        "out": "runs/demo",
        "cross_source": True,
        "scouts": False,
        "architect": False,
        "isolation": "bubblewrap",
        "repairs": 0,
        "review_spec": False,
        "reviewer": False,
        "workflow": "build",
        "project": None,
        "skip_diagnosis": False,
    }
    value.update(changes)
    return value


class RequestAndPlanTest(unittest.TestCase):
    def test_a_request_reads_back_equal(self):
        record = EngineeringRequest.load(request())
        self.assertEqual(record.dump(), request())
        short = {
            k: v for k, v in request().items() if k not in ("cross_source", "scouts", "isolation")
        }
        self.assertEqual(EngineeringRequest.load(short), record)

    def test_a_wrong_request_is_refused(self):
        missing = request()
        del missing["declaration"]
        for value, expected in [
            (request(cross_source="yes"), "cross_source:"),
            (request(isolation="none"), "isolation:"),
            (request(raw=""), "raw:"),
            (missing, "declaration: Field required"),
            (request(repairs=-1), "repairs:"),
            (request(repairs=4), "repairs:"),
            (request(repairs=True), "repairs:"),
            (request(repairs="2"), "repairs:"),
            (request(review_spec="yes"), "review_spec:"),
            (request(review_spec=True), "review_spec needs the architect"),
            (request(reviewer="yes"), "reviewer:"),
        ]:
            with self.subTest(expected=expected), self.assertRaises(RecordError) as caught:
                EngineeringRequest.load(value)
            self.assertIn(expected, str(caught.exception))

    def test_repairs_from_none_to_three(self):
        self.assertEqual(
            EngineeringRequest.load({k: v for k, v in request().items() if k != "repairs"}).repairs,
            0,
        )
        for repairs in range(4):
            self.assertEqual(EngineeringRequest.load(request(repairs=repairs)).repairs, repairs)

    def test_a_spec_is_reviewed_only_when_the_architect_writes_one(self):
        self.assertFalse(EngineeringRequest.load(request()).review_spec)
        record = EngineeringRequest.load(request(architect=True, review_spec=True))
        self.assertTrue(record.review_spec)
        steps = ["profile", "overlap", "architect", "review", "engineer", "gate", "report"]
        self.assertEqual(
            ExecutionPlan.load({"workflow": "build", "steps": steps}).steps[3], "review"
        )
        with self.assertRaises(RecordError) as caught:
            ExecutionPlan.load({"workflow": "build", "steps": ["review", "architect"]})
        self.assertIn("got review, architect", str(caught.exception))

    def test_the_reviewer_comes_after_the_gate_and_is_off_unless_asked(self):
        self.assertFalse(EngineeringRequest.load(request()).reviewer)
        self.assertTrue(EngineeringRequest.load(request(reviewer=True)).reviewer)
        steps = ["profile", "engineer", "gate", "reviewer", "report"]
        self.assertEqual(
            ExecutionPlan.load({"workflow": "build", "steps": steps}).steps[3], "reviewer"
        )
        with self.assertRaises(RecordError) as caught:
            ExecutionPlan.load({"workflow": "build", "steps": ["reviewer", "gate"]})
        self.assertIn("got reviewer, gate", str(caught.exception))

    def test_a_plan_takes_its_steps_once_in_order(self):
        steps = ["profile", "overlap", "cross-source", "engineer", "gate", "report"]
        plan = ExecutionPlan.load({"workflow": "build", "steps": steps})
        self.assertEqual(plan.steps, tuple(steps))
        self.assertEqual(plan.dump(), {"workflow": "build", "steps": steps})
        for steps, expected in [
            (["engineer", "profile"], "got engineer, profile"),
            (["profile", "profile"], "got profile, profile"),
            (["profile", "deploy"], "steps.1:"),
            ([], "steps:"),
        ]:
            with self.subTest(steps=steps), self.assertRaises(RecordError) as caught:
                ExecutionPlan.load({"workflow": "build", "steps": steps})
            self.assertIn(expected, str(caught.exception))
        with self.assertRaises(RecordError):
            ExecutionPlan.load({"workflow": "deploy", "steps": ["profile"]})

    def test_an_operate_request_checks_a_project_and_may_fix_it(self):
        operate = {"workflow": "operate", "project": "/work/project", "cross_source": False}
        record = EngineeringRequest.load(request(**operate))
        self.assertEqual((record.workflow, record.project), ("operate", "/work/project"))
        self.assertEqual(EngineeringRequest.load(request()).workflow, "build")
        # Repairs are the fixes the engineer may make to a copy of the project.
        self.assertEqual(EngineeringRequest.load(request(**operate, repairs=3)).repairs, 3)
        refused = "the operate workflow works on the project it is given, so it takes no"
        for changes, expected in [
            ({"cross_source": True}, f"{refused} cross_source"),
            ({"scouts": True}, f"{refused} scouts"),
            ({"architect": True}, f"{refused} architect"),
            ({"architect": True, "review_spec": True}, f"{refused} architect, review_spec"),
            ({"reviewer": True}, f"{refused} reviewer"),
            ({"repairs": 4}, "repairs:"),
            ({"project": None}, "the operate workflow needs the project to check"),
            ({"project": ""}, "project:"),
        ]:
            with self.subTest(changes=changes), self.assertRaises(RecordError) as caught:
                EngineeringRequest.load(request(**{**operate, **changes}))
            self.assertIn(expected, str(caught.exception))
        with self.assertRaises(RecordError) as caught:
            EngineeringRequest.load(request(project="/work/project"))
        self.assertIn("a project is given only to the operate workflow", str(caught.exception))

    def test_only_an_operate_request_may_leave_the_diagnosis_out(self):
        operate = {"workflow": "operate", "project": "/work/project", "cross_source": False}
        self.assertFalse(EngineeringRequest.load(request(**operate)).skip_diagnosis)
        record = EngineeringRequest.load(request(**operate, skip_diagnosis=True))
        self.assertTrue(record.skip_diagnosis)
        with self.assertRaises(RecordError) as caught:
            EngineeringRequest.load(request(skip_diagnosis=True))
        self.assertIn("skip_diagnosis is only for the operate workflow", str(caught.exception))

    def test_each_workflow_takes_only_its_own_steps(self):
        steps = ["intake", "profile", "overlap", "gate", "diagnostics", "report"]
        plan = ExecutionPlan.load({"workflow": "operate", "steps": steps})
        self.assertEqual(plan.steps, tuple(steps))
        # The engineer is in both: it builds, or it fixes the project handed over.
        fixing = ["intake", "profile", "overlap", "engineer", "gate", "diagnostics", "report"]
        plan = ExecutionPlan.load({"workflow": "operate", "steps": fixing})
        self.assertEqual(plan.steps, tuple(fixing))
        for workflow, steps, expected in [
            ("operate", ["intake", "architect"], "operate workflow does not take architect"),
            ("operate", ["gate", "reviewer"], "operate workflow does not take reviewer"),
            ("build", ["intake", "engineer", "gate"], "build workflow does not take intake"),
            ("build", ["gate", "diagnostics"], "build workflow does not take diagnostics"),
            ("operate", ["diagnostics", "gate"], "got diagnostics, gate"),
        ]:
            with self.subTest(steps=steps), self.assertRaises(RecordError) as caught:
                ExecutionPlan.load({"workflow": workflow, "steps": steps})
            self.assertIn(expected, str(caught.exception))


class ApprovalDecisionTest(unittest.TestCase):
    def test_a_decision_reads_back_equal(self):
        value = {"subject": "spec", "decision": "approved", "sha256": "a" * 64, "reason": ""}
        self.assertEqual(ApprovalDecision.load(value).dump(), value)
        bare = ApprovalDecision.load({"subject": "spec", "decision": "rejected"})
        self.assertEqual((bare.sha256, bare.reason), (None, ""))

    def test_a_wrong_decision_is_refused(self):
        good = {"subject": "spec", "decision": "edited", "sha256": "a" * 64}
        for change, expected in [
            ({"decision": "maybe"}, "decision:"),
            ({"subject": "project"}, "subject:"),
            ({"sha256": "A" * 64}, "sha256:"),
            ({"sha256": "a" * 63}, "sha256:"),
            ({"by": "zak"}, "by:"),
        ]:
            with self.subTest(change), self.assertRaises(RecordError) as caught:
                ApprovalDecision.load({**good, **change})
            self.assertIn(expected, str(caught.exception))


def check(name, subject, status) -> CheckResult:
    return CheckResult(name, subject, status, "detail", {"rows": 3})


class ValidationResultTest(unittest.TestCase):
    def test_a_report_gives_its_verdict_and_failures(self):
        report = ValidationReport(
            (
                check("build", "project", "pass"),
                check("rows", "stg_invoices", "fail"),
                check("total", "stg_invoices", "pass"),
                check("repeat", "project", "skip"),
            ),
            False,
            "gate: FAIL",
        )
        saved = ArtefactRef(
            name="gate-report", path="/r/gate.txt", kind="file", sha256=HASH, attempt=1
        )
        result = ValidationResult.of("duckdb gate", report, saved)
        self.assertEqual(
            result.dump(),
            {
                "validator": "duckdb gate",
                "passed": False,
                "checks": 4,
                "failures": [
                    {
                        "check": "rows",
                        "subject": "stg_invoices",
                        "status": "fail",
                        "feedback": None,
                    },
                    {
                        "check": "repeat",
                        "subject": "project",
                        "status": "skip",
                        "feedback": None,
                    },
                ],
                "report": {
                    "name": "gate-report",
                    "path": "/r/gate.txt",
                    "kind": "file",
                    "sha256": HASH,
                    "attempt": 1,
                },
            },
        )
        self.assertEqual(ValidationResult.load(result.dump()), result)
        passing = ValidationReport((check("build", "project", "pass"),), True, "gate: PASS")
        self.assertEqual(
            ValidationResult.of("duckdb gate", passing).dump(),
            {
                "validator": "duckdb gate",
                "passed": True,
                "checks": 1,
                "failures": [],
                "report": None,
            },
        )

    def test_a_failure_keeps_what_its_validator_lets_an_agent_be_told(self):
        told = CheckResult("rows", "stg_invoices", "fail", "detail", {}, "4 rows, 5 expected")
        report = ValidationReport(
            (told, CheckResult("key", "stg_invoices", "fail", "x")), False, ""
        )
        failures = ValidationResult.of("duckdb gate", report).failures
        self.assertEqual([f.feedback for f in failures], ["4 rows, 5 expected", None])
        # An empty statement says nothing, like no statement.
        empty = CheckResult("rows", "m", "fail", "detail", {}, "")
        quiet = ValidationReport((empty,), False, "")
        self.assertIsNone(ValidationResult.of("duckdb gate", quiet).failures[0].feedback)

    def test_a_verdict_that_disagrees_with_its_checks_is_refused(self):
        failure = {"check": "rows", "subject": "stg_invoices", "status": "fail"}
        for value in [
            {"passed": True, "checks": 2, "failures": [failure]},
            {"passed": False, "checks": 2, "failures": []},
            {"passed": True, "checks": 0, "failures": []},
            {"passed": False, "checks": 1, "failures": [failure, failure]},
            {"passed": False, "checks": 1, "failures": [{**failure, "status": "pass"}]},
        ]:
            with self.subTest(value=value), self.assertRaises(RecordError):
                ValidationResult.load({"validator": "duckdb gate", **value})


if __name__ == "__main__":
    unittest.main()

"""The graph run's command line with the real DuckDB ports and a stand-in claude.

The stand-in is the one the old runner's tests use: the engineer copies the
reference models, which pass the gate, and the cross-source agent answers
with a fixed answer. Runs are unisolated, as there, because the stand-in
records what it saw outside its folder; the sandbox has its own tests.

The recovery test kills the run with SIGKILL from inside the engineer's
call, the way a crash or a closed laptop ends it, then resumes it in a new
process.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import duckdb
from failing_bed import make, variant
from test_engineer import ANSWER, DECLARATION, DEMO_GOAL, REFERENCE_MODELS, STUB

from demo.generate import generate
from tenx import artefacts
from tenx.gate import expected_rows, load_declaration, source_files

ROOT = Path(__file__).resolve().parent.parent

# Started as the engineer while the file STUB_KILL_ONCE names does not exist,
# the stand-in makes it and kills the run that started it (its nearest
# ancestor running tenx.run; an unisolated agent's parent is its keeper).
KILL_ONCE = """
import os, signal, sys
from pathlib import Path
marker = os.environ.get("STUB_KILL_ONCE")
if "tenx:engineer" in sys.argv and marker and not Path(marker).exists():
    Path(marker).write_text("killed")
    pid = os.getppid()
    while b"tenx.run" not in Path(f"/proc/{pid}/cmdline").read_bytes():
        pid = int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[1])
    os.kill(pid, signal.SIGKILL)
    sys.exit(1)
"""

# Started as the engineer with no GATE_REPORT.md in its folder, the stand-in
# copies STUB_FIRST_MODELS, when set, instead of STUB_MODELS: a first attempt
# that fails, then a repair that passes.
FIRST_MODELS = """
if "tenx:engineer" in sys.argv and os.environ.get("STUB_FIRST_MODELS"):
    if not Path("GATE_REPORT.md").exists():
        os.environ["STUB_MODELS"] = os.environ["STUB_FIRST_MODELS"]
"""
CROSSWALK = "intermediate/int_customers_matched_to_accounts.sql"

# Started as an agent STUB_NO_START names, the stand-in ends at once having
# written nothing, as Claude Code does when it cannot start.
NO_START = """
import os, sys
if any(f"tenx:{name}" in sys.argv for name in os.environ.get("STUB_NO_START", "").split()):
    sys.stderr.write("error: Failed to start HTTP Client thread: EAGAIN\\nnote: limit\\n")
    sys.exit(1)
"""

# Started as the architect, the stand-in answers with the hand-written demo
# contract, whose rules the run then counts on the raw files.
ARCHITECT = """
if "tenx:architect" in sys.argv:
    import json
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "num_turns": 10,
        "duration_ms": 61000, "total_cost_usd": 0.0931,
        "modelUsage": {"claude-sonnet-5-5": {
            "inputTokens": 12, "cacheCreationInputTokens": 15000,
            "cacheReadInputTokens": 60000, "outputTokens": 4000, "costBasis": "list"}},
        "permission_denials": [],
        "structured_output": json.loads(Path(os.environ["STUB_CONTRACT"]).read_text()),
    }))
    sys.exit(0)
"""
CONTRACT = ROOT / "tests" / "fixtures" / "demo_contract.json"

# Started as the reviewer, the stand-in asks for one change to a reference
# model, citing a line the model has, and notes the files it was given.
REVIEWER = """
if "tenx:reviewer" in sys.argv:
    import json
    Path(os.environ["STUB_RECORD"]).with_name("reviewer.json").write_text(json.dumps(
        sorted(str(path) for path in Path.cwd().rglob("*") if path.is_file())))
    finding = {
        "severity": "blocking", "model": "stg_billing__customers", "column": "email",
        "file": "models/staging/stg_billing__customers.sql", "line": 3,
        "claim": "Emails are lower-cased.", "evidence": "Line 3: lower(trim(email)).",
    }
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "num_turns": 15,
        "duration_ms": 40000, "total_cost_usd": 0.0612,
        "modelUsage": {"claude-sonnet-5-5": {
            "inputTokens": 12, "cacheCreationInputTokens": 15000,
            "cacheReadInputTokens": 60000, "outputTokens": 3000, "costBasis": "list"}},
        "permission_denials": [],
        "structured_output": {
            "verdict": "request changes", "summary": "One column.", "findings": [finding]},
    }))
    sys.exit(0)
"""

# Started as the diagnostics agent, the stand-in blames the crosswalk's join
# line for the first check PACKET.md lists as failed, quoting that line, and
# notes every file it was given.
DIAGNOSTICS = """
if "tenx:diagnostics" in sys.argv:
    import json, re
    here = Path.cwd()
    Path(os.environ["STUB_RECORD"]).with_name("diagnostics.json").write_text(json.dumps(
        sorted(str(path) for path in here.rglob("*") if path.is_file())))
    packet = (here / "PACKET.md").read_text()
    failed = packet.split("## Checks that failed")[1]
    check, subject = re.search(r"^- `(\\w+)` on `(\\w+)`:", failed, re.M).groups()
    model = "int_customers_matched_to_accounts"
    file = f"project/models/intermediate/{model}.sql"
    lines = (here / file).read_text().splitlines()
    line = 1 + next(n for n, text in enumerate(lines) if "billing_email" in text)
    print(json.dumps({
        "type": "result", "subtype": "success", "is_error": False, "num_turns": 9,
        "duration_ms": 30000, "total_cost_usd": 0.0415,
        "modelUsage": {"claude-sonnet-5-5": {
            "inputTokens": 12, "cacheCreationInputTokens": 15000,
            "cacheReadInputTokens": 50000, "outputTokens": 2500, "costBasis": "list"}},
        "permission_denials": [],
        "structured_output": {
            "summary": "Customers are matched to accounts on the whole email.",
            "facts": [{"claim": "A check failed.", "file": "PACKET.md",
                       "quote": f"`{check}` on `{subject}`"}],
            "causes": [{
                "likelihood": "probable", "cause": "match rule", "model": model,
                "file": file, "line": line, "claim": "Matched on the whole email.",
                "evidence": lines[line - 1].strip(),
                "explains": [{"check": check, "subject": subject}]}],
            "missing": []},
    }))
    sys.exit(0)
"""


class CommandLineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.raw = root / "data"
        generate(11, 20, cls.raw, root / "answers")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        claude = bin_dir / "claude"
        claude.write_text(
            f"#!{sys.executable}\n{NO_START}\n{KILL_ONCE}\n{ARCHITECT}\n{REVIEWER}\n{DIAGNOSTICS}\n"
            f"{FIRST_MODELS}\n{STUB}",
            encoding="utf-8",
        )
        claude.chmod(claude.stat().st_mode | stat.S_IXUSR)
        cls.bin = bin_dir
        # The reference models with a crosswalk on whole addresses, which the
        # gate fails on the expected rows.
        cls.whole_address = root / "whole_address"
        shutil.copytree(REFERENCE_MODELS, cls.whole_address)
        (cls.whole_address / CROSSWALK).write_text(
            "select customers.customer_id, accounts.account_id\n"
            "from {{ ref('stg_billing__customers') }} as customers\n"
            "left join {{ ref('stg_crm__accounts') }} as accounts\n"
            "    on customers.email = accounts.billing_email\n",
            encoding="utf-8",
        )
        cls.first_models = ""

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "run"
        self.record = self.root / "record.json"
        self.no_start = ""

    def tenx(self, *args: str, kill: bool = False) -> subprocess.CompletedProcess:
        environment = {
            **os.environ,
            "STUB_RECORD": str(self.record),
            "STUB_MODELS": str(REFERENCE_MODELS),
            "STUB_ANSWER": json.dumps(ANSWER),
            "STUB_KILL_ONCE": str(self.root / "killed") if kill else "",
            "STUB_FIRST_MODELS": self.first_models,
            "STUB_CONTRACT": str(CONTRACT),
            "STUB_NO_START": self.no_start,
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
        }
        return subprocess.run(
            [sys.executable, "-m", "tenx.run", *args],
            cwd=ROOT,
            env=environment,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def start(self, kill: bool = False, *extra: str) -> subprocess.CompletedProcess:
        return self.tenx(
            "run",
            "--raw",
            str(self.raw),
            "--goal",
            str(DEMO_GOAL),
            "--checks",
            str(DECLARATION),
            "--out",
            str(self.out),
            "--unisolated",
            *extra,
            kill=kill,
        )

    def test_a_run_that_passes_and_its_status(self):
        done = self.start()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("status: passed\n"), done.stdout)
        self.assertIn("gate: PASS (24 passed, 0 failed, 0 not run)", done.stdout)
        self.assertIn("cross-source  success", done.stdout)
        self.assertIn("run           gate PASS", done.stdout)
        self.assertNotIn("did not start", done.stdout)
        seen = json.loads(self.record.read_text())
        self.assertIn("JOINS.md", seen["files"])
        self.assertEqual(Path(seen["cwd"]), self.out / "engineer" / "attempt-1" / "work")
        status = self.tenx("status", "--out", str(self.out))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(
            status.stdout,
            "run: run\n"
            "status: passed\n"
            "attempts: cross-source 1, engineer 1, gate 1\n"
            # 0.1204 + 0.0812, the stand-in's reported costs.
            "charged to the budget: US$0.2016 (Claude Code's estimates, not a bill)\n",
        )
        # A finished run resumes to nothing and says how it ended.
        again = self.tenx("resume", "--out", str(self.out))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertTrue(again.stdout.startswith("status: passed\n"))
        self.assertFalse((self.out / "engineer" / "attempt-2").exists())

    def test_agents_that_did_not_start_are_named_before_the_gate_report(self):
        self.no_start = "engineer"
        done = self.start(False, "--repairs", "1")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertTrue(
            done.stdout.startswith(
                "status: failed\n"
                "reason: the repairs allowed (1) were made\n"
                "did not start: engineer, engineer repair 1 (each ended within 2 s of being "
                "started, having written nothing; charged nothing)\n"
            ),
            done.stdout,
        )
        self.assertRegex(done.stdout, r"\ncross-source +success ")
        self.assertRegex(done.stdout, r"\nengineer repair 1 +did not start ")
        usage = json.loads((self.out / "usage.json").read_text())
        self.assertEqual(
            [(role["role"], role["outcome"]) for role in usage["roles"]],
            [
                ("cross-source", "success"),
                ("engineer", "did not start"),
                ("engineer repair 1", "did not start"),
            ],
        )
        spending = json.loads((self.out / "budget.json").read_text())
        self.assertEqual(
            [(call["charged_usd"], call["basis"]) for call in spending["calls"]],
            [("0.1204", "measured"), ("0", "did not start"), ("0", "did not start")],
        )
        status = self.tenx("status", "--out", str(self.out))
        self.assertEqual(status.returncode, 0, status.stderr)
        # Only the cross-source agent's reported 0.1204.
        self.assertTrue(
            status.stdout.endswith(
                "charged to the budget: US$0.1204 (Claude Code's estimates, not a bill)\n"
            ),
            status.stdout,
        )

    def test_a_run_repaired_after_the_gate_fails(self):
        self.first_models = str(self.whole_address)
        done = self.start(False, "--repairs", "2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("status: passed\n"), done.stdout)
        self.assertIn("engineer repair 1  success", done.stdout)
        first = self.out / "gate" / "attempt-1" / "report.txt"
        self.assertRegex(first.read_text(), r"FAIL\s+expected\s+int_customers_matched")
        told = (self.out / "engineer" / "attempt-2" / "work" / "GATE_REPORT.md").read_text()
        self.assertIn("## expected: int_customers_matched_to_accounts\n", told)
        self.assertIn("(the rows themselves are not shown)", told)
        self.assertNotIn("cus_", told)
        seen = json.loads(self.record.read_text())
        self.assertIn("GATE_REPORT.md", seen["files"])
        usage = json.loads((self.out / "usage.json").read_text())
        self.assertEqual(
            [role["role"] for role in usage["roles"]],
            ["cross-source", "engineer", "engineer repair 1"],
        )

    def test_a_failing_run_is_repaired_by_default(self):
        self.first_models = str(self.whole_address)
        done = self.start(False)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("engineer repair 1  success", done.stdout)
        usage = json.loads((self.out / "usage.json").read_text())
        self.assertEqual(len(usage["roles"]), 3)

    def test_no_repairs_when_turned_off(self):
        self.first_models = str(self.whole_address)
        done = self.start(False, "--repairs", "0")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertTrue(done.stdout.startswith("status: failed\n"), done.stdout)
        self.assertFalse((self.out / "engineer" / "attempt-2").exists())

    def test_a_run_with_the_architect_gives_the_engineer_the_spec(self):
        done = self.start(False, "--architect")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("status: passed\n"), done.stdout)
        self.assertIn("architect     success", done.stdout)
        seen = json.loads(self.record.read_text())
        self.assertIn("SPEC.md", seen["files"])
        spec = self.out / "architect" / "attempt-1" / "SPEC.md"
        given = self.out / "engineer" / "attempt-1" / "work" / "SPEC.md"
        self.assertEqual(given.read_text(), spec.read_text())
        # Each model's rows to keep are the gate's own expected rows for it.
        declared = {model.name: model for model in load_declaration(DECLARATION)}
        con = duckdb.connect()
        files = source_files(self.raw)
        sections = {part.split("`")[0]: part for part in spec.read_text().split("\n## `")[1:]}
        self.assertEqual(set(sections), set(declared))
        for name, model in declared.items():
            with self.subTest(model=name):
                rows = expected_rows(con, model, files[model.source])
                self.assertIn(f"- Rows to keep: {rows.expected_rows}\n", sections[name])
        con.close()
        usage = json.loads((self.out / "usage.json").read_text())
        self.assertEqual(
            [role["role"] for role in usage["roles"]], ["cross-source", "architect", "engineer"]
        )

    def test_a_run_with_the_reviewer_shows_its_advice_and_keeps_the_verdict(self):
        done = self.start(False, "--reviewer")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("status: passed\n"), done.stdout)
        review = self.out / "reviewer" / "attempt-1" / "REVIEW.md"
        self.assertIn(review.read_text() + f"(advice only; saved as {review})\n", done.stdout)
        self.assertIn("Verdict: request changes\n", done.stdout)
        self.assertIn("reviewer      success", done.stdout)
        usage = json.loads((self.out / "usage.json").read_text())
        self.assertEqual(usage["gate"], "PASS")
        self.assertEqual(
            [role["role"] for role in usage["roles"]], ["cross-source", "engineer", "reviewer"]
        )
        # The packet lists every check the real gate passed, with what may be said of it.
        work = self.out / "reviewer" / "attempt-1" / "work"
        packet = (work / "PACKET.md").read_text()
        report = (self.out / "gate" / "attempt-1" / "report.txt").read_text()
        passes = sum(line.startswith("PASS") for line in report.splitlines())
        self.assertIn(f"passed every\ncheck the validator ran ({passes} checks)", packet)
        seen = json.loads(self.record.with_name("reviewer.json").read_text())
        names = {Path(path).relative_to(work).as_posix() for path in seen}
        self.assertIn("project/models/staging/stg_billing__customers.sql", names)
        self.assertFalse(any("declaration" in name or "JOINS" in name for name in names))
        declaration = DECLARATION.read_bytes()
        self.assertFalse(any(Path(path).read_bytes() == declaration for path in seen))

    def waiting(self, done) -> str:
        """The spec a waiting run names, checked against the text it printed."""
        self.assertEqual(done.returncode, 4, done.stderr)
        spec = self.out / "architect" / "attempt-1" / "SPEC.md"
        out = self.out
        self.assertTrue(
            done.stdout.startswith(
                f"status: waiting for approval of the spec\nspec: {spec}\n"
                f"sha256: {artefacts.file_hash(spec)}\n"
                f"the contract it was written from: {spec.with_name('contract.json')}\n"
                f"approve with: python -m tenx.run approve --out {out}\n"
            ),
            done.stdout,
        )
        return done.stdout

    def test_a_reviewed_spec_waits_then_is_approved_in_another_process(self):
        self.waiting(self.start(False, "--architect", "--review-spec"))
        self.assertFalse((self.out / "engineer").exists())
        status = self.tenx("status", "--out", str(self.out))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("status: waiting for approval of the spec\n", status.stdout)
        self.assertIn("attempts: cross-source 1, architect 1\n", status.stdout)
        # Resuming without a decision waits again and starts nothing.
        self.waiting(self.tenx("resume", "--out", str(self.out)))
        self.assertFalse((self.out / "engineer").exists())
        done = self.tenx("approve", "--out", str(self.out))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith("status: passed\n"), done.stdout)
        spec = self.out / "architect" / "attempt-1" / "SPEC.md"
        given = self.out / "engineer" / "attempt-1" / "work" / "SPEC.md"
        self.assertEqual(given.read_text(), spec.read_text())
        again = self.tenx("approve", "--out", str(self.out))
        self.assertEqual(again.returncode, 2)
        self.assertIn("is not waiting for approval", again.stderr)

    def test_an_edited_contract_is_refused_or_used_and_a_spec_can_be_rejected(self):
        self.waiting(self.start(False, "--architect", "--review-spec"))
        contract = json.loads(CONTRACT.read_text())
        contract["models"][0]["exclusions"][0]["where"] = "no_such_column = 1"
        broken = self.root / "broken.json"
        broken.write_text(json.dumps(contract))
        refused = self.tenx("approve", "--out", str(self.out), "--contract", str(broken))
        self.assertEqual(refused.returncode, 4, refused.stderr)
        self.assertIn("last answer refused: the edited contract cannot be used: ", refused.stdout)
        self.assertIn("no_such_column", refused.stdout)
        self.assertFalse((self.out / "engineer").exists())
        contract = json.loads(CONTRACT.read_text())
        contract["assumptions"] = ["Reviewed by a person."]
        mine = self.root / "mine.json"
        mine.write_text(json.dumps(contract))
        done = self.tenx("approve", "--out", str(self.out), "--contract", str(mine))
        self.assertEqual(done.returncode, 0, done.stderr)
        given = (self.out / "engineer" / "attempt-1" / "work" / "SPEC.md").read_text()
        self.assertEqual(given, (self.out / "review" / "attempt-2" / "SPEC.md").read_text())
        self.assertIn("- Reviewed by a person.\n", given)

    def test_a_rejected_spec_stops_the_run(self):
        self.waiting(self.start(False, "--architect", "--review-spec"))
        done = self.tenx("reject", "--out", str(self.out), "--reason", "wrong grain")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertTrue(
            done.stdout.startswith("status: stopped\nreason: spec rejected: wrong grain\n"),
            done.stdout,
        )
        self.assertFalse((self.out / "engineer").exists())

    def test_a_review_needs_the_architect(self):
        done = self.start(False, "--review-spec")
        self.assertEqual(done.returncode, 2)
        self.assertIn("--review-spec needs --architect", done.stderr)
        self.assertFalse(self.out.exists())

    def test_repairs_outside_none_to_three_are_refused(self):
        for value in ("-1", "4", "two"):
            with self.subTest(value=value):
                done = self.start(False, "--repairs", value)
                self.assertEqual(done.returncode, 2)
                self.assertIn("--repairs", done.stderr)
                self.assertFalse(self.out.exists())

    def diagnose(self, project: Path, *extra: str) -> subprocess.CompletedProcess:
        return self.tenx(
            "diagnose",
            "--project",
            str(project),
            "--raw",
            str(self.raw),
            "--goal",
            str(DEMO_GOAL),
            "--checks",
            str(DECLARATION),
            "--out",
            str(self.out),
            "--unisolated",
            *extra,
        )

    def test_a_failing_project_is_diagnosed_and_left_as_it_was(self):
        project = make(variant("crosswalk_whole_email"), self.root / "project")
        before = {p: p.read_bytes() for p in sorted(project.rglob("*")) if p.is_file()}
        done = self.diagnose(project)
        self.assertEqual(done.returncode, 1, done.stderr)
        copy = self.out / "project"
        self.assertTrue(
            done.stdout.startswith(
                f"status: failed\nproject: {project.resolve()} (checked as a copy in {copy})\n"
            ),
            done.stdout,
        )
        written = self.out / "diagnostics" / "attempt-1" / "DIAGNOSIS.md"
        self.assertIn(written.read_text() + f"(advice only; saved as {written})\n", done.stdout)
        self.assertIn("int_customers_matched_to_accounts`, match rule", done.stdout)
        self.assertEqual(
            {p: p.read_bytes() for p in sorted(project.rglob("*")) if p.is_file()}, before
        )
        usage = json.loads((self.out / "usage.json").read_text())
        self.assertEqual(usage["gate"], "FAIL")
        self.assertEqual([role["role"] for role in usage["roles"]], ["diagnostics"])
        work = self.out / "diagnostics" / "attempt-1" / "work"
        seen = json.loads(self.record.with_name("diagnostics.json").read_text())
        names = {Path(path).relative_to(work).as_posix() for path in seen}
        self.assertLessEqual({"build/dbt.log", "build/run_results.json", "PACKET.md"}, names)
        declaration = DECLARATION.read_bytes()
        for path in seen:
            text = Path(path).read_bytes()
            self.assertNotEqual(text, declaration)
            self.assertNotIn(str(self.root).encode(), text, path)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_a_failing_project_is_fixed_in_a_copy_and_the_fix_proposed_as_a_diff(self):
        # The stand-in engineer copies the reference models, which repair the variant.
        project = make(variant("crosswalk_whole_email"), self.root / "project")
        before = {p: p.read_bytes() for p in sorted(project.rglob("*")) if p.is_file()}
        done = self.diagnose(project, "--fixes", "1")
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        attempt = self.out / "engineer" / "attempt-1"
        self.assertTrue(
            done.stdout.startswith(
                "status: passed\n"
                f"project: {project.resolve()} (not changed; checked as a copy in "
                f"{self.out / 'project'})\n"
                "as handed over: 1 of 24 checks failed or could not run\n"
                f"fix: {attempt / 'work'}\n"
                f"proposed change: {attempt / 'FIX.diff'} (review it, then apply it)\n"
            ),
            done.stdout,
        )
        self.assertIn("gate: PASS", done.stdout)
        self.assertEqual(
            {p: p.read_bytes() for p in sorted(project.rglob("*")) if p.is_file()}, before
        )
        given = json.loads(self.record.read_text())["files"]
        self.assertLessEqual(
            {"DIAGNOSIS.md", "GATE_REPORT.md", "GOAL.md", "profiles.yml", "dbt_project.yml"},
            set(given),
        )
        usage = json.loads((self.out / "usage.json").read_text())
        self.assertEqual([role["role"] for role in usage["roles"]], ["diagnostics", "engineer"])
        # Applied to the project as handed over, the diff gives the fix's models.
        applied = self.root / "applied"
        shutil.copytree(project, applied)
        diff = (attempt / "FIX.diff").read_text()
        self.assertIn(f"+++ b/models/{CROSSWALK}\n", diff)
        self.assertNotIn("profiles.yml", diff)
        (applied / "FIX.diff").write_text(diff)
        result = subprocess.run(
            ["git", "apply", "FIX.diff"], cwd=applied, capture_output=True, text=True, check=False
        )
        self.assertEqual(result.returncode, 0, result.stderr)

        def models(folder):
            return {
                p.relative_to(folder).as_posix(): p.read_text()
                for p in sorted((folder / "models").rglob("*"))
                if p.is_file()
            }

        self.assertEqual(models(applied), models(attempt / "work"))

    def test_fixes_outside_none_to_three_are_refused(self):
        done = self.diagnose(self.root, "--fixes", "4")
        self.assertEqual(done.returncode, 2)
        self.assertIn("--fixes", done.stderr)
        self.assertFalse(self.out.exists())

    def test_a_folder_that_is_not_a_project_is_refused(self):
        done = self.diagnose(self.root)
        self.assertEqual(done.returncode, 2)
        self.assertIn(f"{self.root} is not a project folder with a dbt_project.yml", done.stderr)
        self.assertFalse(self.out.exists())

    def test_refusals_write_nothing(self):
        self.out.mkdir()
        (self.out / "left.txt").write_text("from before")
        refused = self.start()
        self.assertEqual(refused.returncode, 2)
        self.assertIn("must be empty", refused.stderr)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["left.txt"])
        for command in ("status", "resume"):
            with self.subTest(command=command):
                done = self.tenx(command, "--out", str(self.root / "nothing"))
                self.assertEqual(done.returncode, 2)
                self.assertIn("no run is saved in", done.stderr)
                self.assertFalse((self.root / "nothing").exists())

    def test_a_run_killed_in_the_engineer_resumes_there(self):
        killed = self.start(kill=True)
        self.assertEqual(killed.returncode, -9, killed.stderr)
        status = self.tenx("status", "--out", str(self.out))
        self.assertIn("status: stopped part way; next step: engineer\n", status.stdout)
        self.assertIn("attempts: cross-source 1\n", status.stdout)
        profiles = sorted((self.out / "profile").iterdir())
        made = {path.name: path.stat().st_mtime_ns for path in profiles}
        cross_source = self.record.with_name("record.json.cross-source")
        cross_source.unlink()
        resumed = self.tenx("resume", "--out", str(self.out))
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertIn("gate: PASS (24 passed, 0 failed, 0 not run)", resumed.stdout)
        # Profile, overlap and the cross-source agent did not run again.
        self.assertFalse(cross_source.exists())
        self.assertEqual({p.name: p.stat().st_mtime_ns for p in profiles}, made)
        self.assertEqual(
            sorted(p.name for p in (self.out / "cross-source").iterdir()), ["attempt-1"]
        )
        # The engineer started again, in a new attempt with a clean project.
        seen = json.loads(self.record.read_text())
        self.assertEqual(Path(seen["cwd"]), self.out / "engineer" / "attempt-2" / "work")
        self.assertNotIn("models/staging", seen["files"])
        # The killed call is charged its whole reservation: 0.1204 + 0.75 + 0.0812.
        spending = json.loads((self.out / "budget.json").read_text())
        self.assertEqual(Decimal(spending["spent_usd"]), Decimal("0.9516"))
        self.assertEqual(
            [(call["role"], call["basis"]) for call in spending["calls"]],
            [
                ("cross-source", "measured"),
                ("engineer", "whole reservation"),
                ("engineer", "measured"),
            ],
        )
        usage = json.loads((self.out / "usage.json").read_text())
        self.assertEqual([role["turns"] for role in usage["roles"]], [9, 7])


if __name__ == "__main__":
    unittest.main()

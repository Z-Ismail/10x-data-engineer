"""Stand-in ports for the build graph's tests, which record every call made to them."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from tenx.domain import EngineeringRequest
from tenx.graph.build import CHECKPOINT_FILE, Toolkit, build_graph, config
from tenx.graph.checkpoints import open_checkpoints
from tenx.policy import Budget, Policy
from tenx.ports import (
    BUILD_RECORD,
    COUNT_KEPT,
    OVERLAP,
    PREPARE,
    PROFILE,
    RUN_AGENT,
    SCAFFOLD,
    STRUCTURED_ANSWER,
    VALIDATE,
    AgentRun,
    CheckResult,
    KeptRows,
    Mounts,
    PlatformError,
    Role,
    ValidationReport,
)
from tenx.sandbox import Unisolated

ENGINEER = Role("engineer", "tenx:engineer", "Build what GOAL.md asks for.", ("Edit",), 60)
CROSS_SOURCE = Role(
    "cross-source", "tenx:cross-source", "Work out the joins.", (), 20, json_schema={}
)
ARCHITECT = Role(
    "architect", "tenx:architect", "Write the spec.", (), 15, json_schema={}, kind="cross-source"
)
REVIEWER = Role(
    "reviewer", "tenx:reviewer", "Review the project.", (), 20, json_schema={}, kind="cross-source"
)
DIAGNOSTICS = Role(
    "diagnostics", "tenx:diagnostics", "Find why.", (), 20, json_schema={}, kind="cross-source"
)
# One table, as a profiler describes it.
PROFILE_JSON = {"table": "shop.orders", "columns": [{"name": "id"}, {"name": "email"}]}
ANSWER = {
    "joins": [
        {
            "left": "shop.orders.email",
            "right": "shop.orders.id",
            "prepare": "Lower-case the email.",
            "cardinality": "many-to-one",
            "unmatched": "Test orders.",
            "evidence": "overlap.txt.",
        }
    ],
    "cautions": ["Check for shared domains."],
}

# A contract for that table, as the architect answers.
CONTRACT = {
    "models": [
        {
            "name": "stg_shop__orders",
            "layer": "staging",
            "grain": "One row per order.",
            "key": ["order_id"],
            "source": "shop.orders",
            "columns": [
                {"name": "order_id", "from": ["shop.orders.id"], "description": "The order."}
            ],
            "exclusions": [
                {"name": "tests", "reason": "Not real.", "rule": "where", "where": "id = '0'"}
            ],
            "totals": [],
        }
    ],
    "assumptions": ["Orders with ID 0 are tests."],
    "questions": [],
}


# The reviewer's answer about the stand-in engineer's one model.
REVIEW = {
    "verdict": "request changes",
    "summary": "The orders model holds a constant.",
    "findings": [
        {
            "severity": "blocking",
            "model": "orders",
            "column": "",
            "file": "models/orders.sql",
            "line": 1,
            "claim": "The model selects the number 1 instead of the orders.",
            "evidence": "Line 1: select 1.",
        }
    ],
}


# The diagnostics agent's answer about the stand-in project that fails on rows.
DIAGNOSIS = {
    "summary": "The orders model selects a constant, so its rows are wrong.",
    "facts": [
        {
            "claim": "The rows check failed on orders.",
            "file": "PACKET.md",
            "quote": "`rows` on `orders`",
        }
    ],
    "causes": [
        {
            "likelihood": "probable",
            "cause": "other",
            "model": "orders",
            "file": "project/models/orders.sql",
            "line": 1,
            "claim": "The model selects the number 1 instead of the orders.",
            "evidence": "Line 1: select 1.",
            "explains": [{"check": "rows", "subject": "orders"}],
        }
    ],
    "missing": [],
}


def report(cost=0.1, turns=5, answer=None, basis="list") -> dict:
    """A report as ``claude -p --output-format json`` gives one."""
    made = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": turns,
        "duration_ms": 1000 * turns,
        "total_cost_usd": cost,
        "modelUsage": {
            "claude-sonnet-5-5": {
                "inputTokens": 10,
                "cacheCreationInputTokens": 100,
                "cacheReadInputTokens": 1000,
                "outputTokens": 50,
                "costBasis": basis,
            }
        },
        "permission_denials": [],
    }
    if answer is not None:
        made["structured_output"] = answer
    return made


class Fakes:
    """Ports that do their work in plain Python and note each call in ``calls``."""

    def __init__(self, missing: dict | None = None) -> None:
        self.calls: list[str] = []
        self.missing = missing or {}
        # What each agent reports, by role name; None writes no report.
        self.reports = {
            "cross-source": report(0.07, 9, ANSWER),
            "architect": report(0.09, 10, CONTRACT),
            "engineer": report(0.11, 18),
            "reviewer": report(0.06, 15, REVIEW),
            "diagnostics": report(0.05, 9, DIAGNOSIS),
        }
        # Whether the stand-in gate keeps a record of its build, as dbt's would.
        self.records_builds = False
        self.verdict = True
        # When set, how many checks fail at each validation in turn (0 passes).
        self.failing: list[int] | None = None
        # Called with the engineer's folder after it writes its model.
        self.engineer_also = None
        # Roles whose agents end at once having written nothing, as Claude
        # Code does when it cannot start.
        self.not_started: set[str] = set()
        self.seen: dict[str, list[str]] = {}

    def _capable(self, port: str, all_of: set[str]) -> frozenset[str]:
        return frozenset(all_of - set(self.missing.get(port, ())))

    # SourceProfiler
    def profiler_capabilities(self):
        return self._capable("profiler", {PROFILE, OVERLAP, COUNT_KEPT})

    def profile(self, raw: Path, out: Path) -> list[dict]:
        self.calls.append("profile")
        out.mkdir(parents=True)
        (out / "shop.orders.json").write_text(json.dumps(PROFILE_JSON))
        (out / "shop.orders.txt").write_text("table shop.orders\n")
        return [PROFILE_JSON]

    def overlap(self, raw: Path, out: Path) -> dict:
        self.calls.append("overlap")
        out.mkdir(parents=True)
        (out / "overlap.txt").write_text("no pairs\n")
        (out / "overlap.json").write_text("{}\n")
        return {}

    def count_kept(self, contract, raw, workdir, sandbox=None, hidden=()) -> dict:
        """Six rows a model, one left out by each rule; a rule naming ``nope`` does not run."""
        self.calls.append("count")
        counts = {}
        for model in contract["models"]:
            rules = model["exclusions"]
            if any("nope" in rule["where"] for rule in rules):
                raise PlatformError(f"model {model['name']}: no column nope")
            counts[model["name"]] = KeptRows(
                6, tuple((r["name"], 1) for r in rules), 6 - len(rules)
            )
        return counts

    # TransformEngine
    def scaffold(self, project: Path, raw: Path) -> None:
        self.calls.append("scaffold")
        (project / "dbt_project.yml").write_text(f"raw_dir: {raw}\n")
        (project / "models").mkdir()

    def prepare(self, project: Path, raw: Path) -> list[str]:
        """Write the stand-in's connection; a project named ``unpreparable`` is refused."""
        self.calls.append("prepare")
        if "unpreparable" in (project / "dbt_project.yml").read_text():
            raise PlatformError(f"{project / 'dbt_project.yml'} has a vars block without raw_dir")
        (project / "profiles.yml").write_text(f"fake profile for {raw.name}\n")
        return ["profiles.yml"]

    # AgentBackend
    def run_agent(self, role, workspace, report_file, timeout, sandbox=None, mounts=None):
        self.calls.append(role.name)
        self.seen[role.name] = sorted(
            path.relative_to(workspace).as_posix() for path in workspace.rglob("*")
        )
        if role.name in self.not_started:
            return AgentRun(1, None, message="error: cannot start", ran_for=0.1, wrote=False)
        if role.name == "engineer":
            (workspace / "models" / "orders.sql").write_text("select 1\n")
            if self.engineer_also is not None:
                self.engineer_also(workspace)
        made = self.reports.get(role.name)
        if made is None:
            return AgentRun(1, None, message="crashed")
        report_file.write_text(json.dumps(made))
        return AgentRun(0, made)

    # Validator
    def validate(self, project, raw, declaration, workdir, sandbox=None, hidden=()):
        self.calls.append("gate")
        (workdir / "built.duckdb").write_text("tables\n")
        if self.records_builds:
            (workdir / "logs").mkdir()
            (workdir / "logs" / "dbt.log").write_text(f"Running in {project}\nDone.\n")
        if self.failing is not None:
            failing = self.failing.pop(0)
            results = (
                CheckResult("build", "project", "pass", "built"),
                CheckResult(
                    "rows", "orders", "fail" if failing else "pass", "5 rows", {}, "5 of 6 rows"
                ),
                CheckResult("key", "orders", "fail" if failing > 1 else "pass", "1 repeated"),
            )
            verdict = not failing
            return ValidationReport(results, verdict, f"gate {failing} failing\n")
        status = "pass" if self.verdict else "fail"
        results = (
            CheckResult("build", "project", "pass", "built"),
            CheckResult("rows", "orders", status, "6 rows"),
        )
        return ValidationReport(results, self.verdict, f"gate {status}\n")

    def build_record(self, workdir: Path) -> dict[str, Path]:
        return {"dbt.log": workdir / "logs" / "dbt.log"}

    def toolkit(self, out: Path, policy: Policy | None = None, budget: Budget | None = None):
        fakes = self

        def port(name: str, capabilities, **methods):
            kind = type(name, (), {"name": name, "capabilities": lambda self: capabilities()})
            made = kind()
            for method, function in methods.items():
                setattr(made, method, function)
            return made

        plugin = out / "plugin"
        (plugin / "agents").mkdir(parents=True, exist_ok=True)
        for agent in ("engineer", "cross-source", "architect", "reviewer", "diagnostics"):
            (plugin / "agents" / f"{agent}.md").write_text(f"You are the {agent}.\n")
        return Toolkit(
            profiler=port(
                "fake profiler",
                fakes.profiler_capabilities,
                profile=fakes.profile,
                overlap=fakes.overlap,
                count_kept=fakes.count_kept,
            ),
            engine=port(
                "fake engine",
                lambda: fakes._capable("engine", {SCAFFOLD, PREPARE}),
                scaffold=fakes.scaffold,
                prepare=fakes.prepare,
            ),
            validator=port(
                "fake gate",
                lambda: fakes._capable(
                    "validator", {VALIDATE, BUILD_RECORD} if fakes.records_builds else {VALIDATE}
                ),
                validate=fakes.validate,
                build_record=fakes.build_record,
            ),
            backend=port(
                "fake backend",
                lambda: fakes._capable("backend", {RUN_AGENT, STRUCTURED_ANSWER}),
                run=fakes.run_agent,
            ),
            sandbox=Unisolated(),
            roles={
                "engineer": ENGINEER,
                "cross-source": CROSS_SOURCE,
                "architect": ARCHITECT,
                "reviewer": REVIEWER,
                "diagnostics": DIAGNOSTICS,
            },
            mounts=lambda workspace, raw: Mounts(workspace=workspace),
            plugin=plugin,
            hidden=(),
            budget=budget or Budget(policy),
            timeout=60,
        )


class GraphCase:
    """A temporary run folder with raw files, a goal and a declaration."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.raw = self.root / "raw"
        self.raw.mkdir()
        (self.raw / "orders.csv").write_text("id,email\n1,a@x.com\n")
        self.goal = self.root / "goal.md"
        self.goal.write_text("Build orders.\n")
        self.declaration = self.root / "checks.json"
        self.declaration.write_text("{}\n")
        self.out = self.root / "run"
        self.out.mkdir()

    def request(self, **changes) -> EngineeringRequest:
        fields = {
            "run_id": "run",
            "raw": str(self.raw),
            "goal": str(self.goal),
            "declaration": str(self.declaration),
            "out": str(self.out),
            "isolation": "unisolated",
        }
        return EngineeringRequest(**{**fields, **changes})

    def invoke(self, toolkit, request=None, nodes=None, resume=False):
        """Run (or resume) the graph to its end; return the final state."""
        with open_checkpoints(self.out / CHECKPOINT_FILE) as saver:
            app = build_graph(toolkit, nodes).compile(checkpointer=saver)
            start = None if resume else {"run_id": "run", "request": request.dump()}
            return app.invoke(start, config("run"), durability="sync")
